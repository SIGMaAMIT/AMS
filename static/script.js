const API = "http://localhost:8000";

async function fetchStudents() {
    const res = await fetch(`${API}/students/`);
    const data = await res.json();

    const list = document.getElementById("studentList");
    list.innerHTML = "";

    data.forEach(student => {
        list.innerHTML += `
            <div class="student-item">
                ${student.name} (Roll: ${student.roll_no})
                <button onclick="deleteStudent(${student.id})">Delete</button>
                <button onclick="markAttendance(${student.id}, 'Present')">Present</button>
                <button onclick="markAttendance(${student.id}, 'Absent')">Absent</button>
            </div>
        `;
    });
}

async function addStudent() {
    const name = document.getElementById("name").value;
    const roll = document.getElementById("roll").value;

    await fetch(`${API}/add_student/`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
            name: name,
            roll_no: parseInt(roll)
        })
    });

    fetchStudents();
}

async function deleteStudent(id) {
    await fetch(`${API}/delete_student/${id}`, {
        method: "DELETE"
    });
    fetchStudents();
}

async function markAttendance(id, status) {
    const today = new Date().toISOString().split("T")[0];

    await fetch(`${API}/mark_attendance/`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
            student_id: id,
            date: today,
            status: status
        })
    });

    alert("Attendance Marked: " + status);
}

fetchStudents();