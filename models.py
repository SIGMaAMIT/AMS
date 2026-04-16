from sqlalchemy import Column, Integer, String, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True)
    password = Column(String)
    role = Column(String)


class Subject(Base):
    __tablename__ = "subjects"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    # Optional catalog fields for transcripts / attendance reports.
    code = Column(String, index=True, nullable=True)
    credit = Column(String, nullable=True)
    # Branch-scoped subject. Admin assigns subjects to exactly one branch.
    branch = Column(String, index=True)

    attendance = relationship("Attendance", back_populates="subject")
    teacher_assignments = relationship(
        "TeacherSubjectAssignment", back_populates="subject"
    )


class TeacherSubjectAssignment(Base):
    __tablename__ = "teacher_subject_assignments"

    id = Column(Integer, primary_key=True, index=True)
    teacher_id = Column(Integer, ForeignKey("users.id"), index=True)
    subject_id = Column(Integer, ForeignKey("subjects.id"), index=True)
    # Display name on reports (e.g. "Dr. Mostafa Zaman"). Falls back to teacher username if empty.
    faculty_name = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("teacher_id", "subject_id", name="uq_teacher_subject"),
    )

    subject = relationship("Subject", back_populates="teacher_assignments")


class Student(Base):
    __tablename__ = "students"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    roll_no = Column(String)   # ✅ FIXED
    branch = Column(String)
    batch = Column(String, nullable=True)
    program = Column(String, nullable=True)

    attendance = relationship("Attendance", back_populates="student")


class Attendance(Base):
    __tablename__ = "attendance"

    id = Column(Integer, primary_key=True, index=True)
    student_id = Column(Integer, ForeignKey("students.id"))
    date = Column(String)
    status = Column(String)
    # Subject-specific attendance.
    subject_id = Column(Integer, ForeignKey("subjects.id"), nullable=True, index=True)

    student = relationship("Student", back_populates="attendance")
    subject = relationship("Subject", back_populates="attendance")