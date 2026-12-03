import unittest
from fastapi.testclient import TestClient
from notetrace_backend.main import app
from notetrace_backend.database import init_db, execute

class TestPomodoroAssignFeature(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)
        cls.client.post("/api/auth/register", json={
            "username": "admin",
            "password": "Phase1!Test"
        })
        login = cls.client.post("/api/auth/login", json={
            "username": "admin",
            "password": "Phase1!Test"
        })
        cls.token = login.json().get("token")
        cls.headers = {"Authorization": f"Bearer {cls.token}"}

    def setUp(self):
        # Clear out focus sessions for a clean test state
        execute("DELETE FROM focus_sessions")

    def test_start_unassigned_pomodoro_and_complete(self):
        """Test starting a Pomodoro without a task, recording time, and verifying it is marked unassigned."""
        # 1. Start session with no task or note assigned
        start_res = self.client.post("/api/focus/start", json={
            "session_type": "focus",
            "duration_min": 25
        }, headers=self.headers)
        self.assertEqual(start_res.status_code, 200)
        session = start_res.json()["session"]
        self.assertEqual(session["status"], "active")
        self.assertIsNone(session["note_id"])
        self.assertIsNone(session["item_uuid"])
        session_id = session["id"]

        # 2. Complete session with 1500 seconds (25 minutes) recorded
        comp_res = self.client.post("/api/focus/complete", json={
            "actual_sec": 1500
        }, headers=self.headers)
        self.assertEqual(comp_res.status_code, 200)
        self.assertEqual(comp_res.json()["actual_sec"], 1500)

        # 3. Check unassigned sessions endpoint - time must be tracked here!
        unassigned_res = self.client.get("/api/focus/unassigned", headers=self.headers)
        self.assertEqual(unassigned_res.status_code, 200)
        unassigned_data = unassigned_res.json()
        self.assertEqual(unassigned_data["count"], 1)
        self.assertEqual(unassigned_data["total_unassigned_sec"], 1500)
        self.assertEqual(unassigned_data["unassigned"][0]["id"], session_id)

        # 4. Check history includes is_assigned=False
        hist_res = self.client.get("/api/focus/history", headers=self.headers)
        self.assertEqual(hist_res.status_code, 200)
        history = hist_res.json()["history"]
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["is_assigned"])

    def test_stop_session_records_elapsed_time(self):
        """Test stopping a Pomodoro early still records time so no time is left untracked."""
        start_res = self.client.post("/api/focus/start", json={
            "session_type": "focus",
            "duration_min": 50
        }, headers=self.headers)
        self.assertEqual(start_res.status_code, 200)

        # Stop session after 12 minutes (720 seconds) with save_time=True
        stop_res = self.client.post("/api/focus/stop", json={
            "save_time": True,
            "actual_sec": 720
        }, headers=self.headers)
        self.assertEqual(stop_res.status_code, 200)
        self.assertTrue(stop_res.json()["saved_as_completed"])
        self.assertEqual(stop_res.json()["actual_sec"], 720)

        # Verify it was saved as completed in history
        hist_res = self.client.get("/api/focus/history", headers=self.headers)
        history = hist_res.json()["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "completed")
        self.assertEqual(history[0]["actual_sec"], 720)

    def test_assign_completed_session_to_checklist_item(self):
        """Test assigning a completed unassigned Pomodoro session to any checklist task."""
        # 1. Create a note and checklist item
        n_res = self.client.post("/api/notes", json={"title": "Sprint Board", "kind": "checklist"}, headers=self.headers)
        note_id = n_res.json()["id"]

        item_res = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Implement OAuth2 flow"}, headers=self.headers)
        item_uuid = item_res.json()["items"][0]["uuid"]

        # 2. Run and complete an unassigned Pomodoro session
        self.client.post("/api/focus/start", json={"duration_min": 25}, headers=self.headers)
        comp_res = self.client.post("/api/focus/complete", json={"actual_sec": 1500}, headers=self.headers)
        session_id = comp_res.json()["session"]["id"]

        # Verify it is unassigned initially
        u_res1 = self.client.get("/api/focus/unassigned", headers=self.headers)
        self.assertEqual(u_res1.json()["count"], 1)

        # 3. Assign this completed session back to the checklist task
        assign_res = self.client.post("/api/focus/assign", json={
            "session_id": session_id,
            "note_id": note_id,
            "item_uuid": item_uuid,
            "notes": "Focused work on OAuth2"
        }, headers=self.headers)
        self.assertEqual(assign_res.status_code, 200)
        updated = assign_res.json()["session"]
        self.assertEqual(updated["note_id"], note_id)
        self.assertEqual(updated["item_uuid"], item_uuid)
        self.assertEqual(updated["note_title"], "Sprint Board")
        self.assertEqual(updated["item_text"], "Implement OAuth2 flow")

        # 4. It should NO LONGER be unassigned
        u_res2 = self.client.get("/api/focus/unassigned", headers=self.headers)
        self.assertEqual(u_res2.json()["count"], 0)

        # 5. Check history reflects the assignment
        hist_res = self.client.get("/api/focus/history", headers=self.headers)
        history = hist_res.json()["history"]
        self.assertEqual(len(history), 1)
        self.assertTrue(history[0]["is_assigned"])
        self.assertEqual(history[0]["item_text"], "Implement OAuth2 flow")

    def test_assign_via_rest_session_id_url(self):
        """Test assigning via /api/focus/sessions/{session_id}/assign endpoint."""
        # Create a note
        n_res = self.client.post("/api/notes", json={"title": "Architecture Doc", "body_md": "Notes"}, headers=self.headers)
        note_id = n_res.json()["id"]

        # Start and complete unassigned session
        start_res = self.client.post("/api/focus/start", json={"duration_min": 30}, headers=self.headers)
        sess_id = start_res.json()["session"]["id"]
        self.client.post("/api/focus/complete", json={"session_id": sess_id, "actual_sec": 1800}, headers=self.headers)

        # Assign directly using URL parameter
        assign_res = self.client.post(f"/api/focus/sessions/{sess_id}/assign", json={
            "note_id": note_id,
            "notes": "Drafted system diagram"
        }, headers=self.headers)
        self.assertEqual(assign_res.status_code, 200)
        self.assertEqual(assign_res.json()["session"]["note_id"], note_id)
        self.assertEqual(assign_res.json()["session"]["note_title"], "Architecture Doc")

    def test_reassign_session_to_another_task(self):
        """Test that an assigned session can be easily reassigned to another task."""
        n_res = self.client.post("/api/notes", json={"title": "Tasks", "kind": "checklist"}, headers=self.headers)
        note_id = n_res.json()["id"]

        i1 = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Task A"}, headers=self.headers).json()["items"][0]["uuid"]
        i2 = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Task B"}, headers=self.headers).json()["items"][1]["uuid"]

        # Start assigned to Task A
        self.client.post("/api/focus/start", json={"note_id": note_id, "item_uuid": i1}, headers=self.headers)
        c = self.client.post("/api/focus/complete", json={"actual_sec": 1200}, headers=self.headers)
        session_id = c.json()["session"]["id"]

        # Reassign to Task B
        r_res = self.client.post("/api/focus/assign", json={
            "session_id": session_id,
            "note_id": note_id,
            "item_uuid": i2,
            "notes": "Task B"
        }, headers=self.headers)
        self.assertEqual(r_res.status_code, 200)
        self.assertEqual(r_res.json()["session"]["item_uuid"], i2)
        self.assertEqual(r_res.json()["session"]["item_text"], "Task B")

    def test_focus_summary_and_task_aggregation(self):
        """Test /api/focus/summary returns breakdown by item and note."""
        n_res = self.client.post("/api/notes", json={"title": "Work Project", "kind": "checklist"}, headers=self.headers)
        note_id = n_res.json()["id"]

        item = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Write Unit Tests"}, headers=self.headers).json()["items"][0]["uuid"]

        # Session 1: assigned to task (1500s = 25m)
        self.client.post("/api/focus/start", json={"note_id": note_id, "item_uuid": item}, headers=self.headers)
        self.client.post("/api/focus/complete", json={"actual_sec": 1500}, headers=self.headers)

        # Session 2: unassigned (600s = 10m)
        self.client.post("/api/focus/start", json={}, headers=self.headers)
        self.client.post("/api/focus/complete", json={"actual_sec": 600}, headers=self.headers)

        # Check summary
        summary_res = self.client.get("/api/focus/summary", headers=self.headers)
        self.assertEqual(summary_res.status_code, 200)
        data = summary_res.json()

        self.assertEqual(data["total_sec"], 2100)
        self.assertEqual(data["total_count"], 2)
        self.assertEqual(data["unassigned_sec"], 600)
        self.assertEqual(data["unassigned_count"], 1)
        self.assertEqual(data["assigned_sec"], 1500)

        # Check by_item breakdown
        self.assertIn(item, data["by_item"])
        self.assertEqual(data["by_item"][item]["total_sec"], 1500)
        self.assertEqual(data["by_item"][item]["session_count"], 1)

        # Check by_note breakdown
        self.assertIn(str(note_id), data["by_note"])
        self.assertEqual(data["by_note"][str(note_id)]["total_sec"], 1500)

    def test_delete_session(self):
        """Test deleting a focus session."""
        start_res = self.client.post("/api/focus/start", json={"duration_min": 15}, headers=self.headers)
        sess_id = start_res.json()["session"]["id"]
        self.client.post("/api/focus/complete", json={"session_id": sess_id, "actual_sec": 900}, headers=self.headers)

        del_res = self.client.delete(f"/api/focus/sessions/{sess_id}", headers=self.headers)
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.json()["ok"])

        hist_res = self.client.get("/api/focus/history", headers=self.headers)
        self.assertEqual(len(hist_res.json()["history"]), 0)

    def test_complete_already_completed_session_returns_409(self):
        """A second device/tab attempting to complete an already-completed session gets 409 Conflict."""
        start_res = self.client.post("/api/focus/start", json={"duration_min": 25}, headers=self.headers)
        sess_id = start_res.json()["session"]["id"]

        first = self.client.post("/api/focus/complete", json={"session_id": sess_id, "actual_sec": 1500}, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        first_completed_at = first.json()["session"]["completed_at"]

        second = self.client.post("/api/focus/complete", json={"session_id": sess_id, "actual_sec": 1500}, headers=self.headers)
        self.assertEqual(second.status_code, 409)

        hist = self.client.get("/api/focus/history", headers=self.headers).json()["history"]
        self.assertEqual(hist[0]["completed_at"], first_completed_at)

    def test_atomic_advance_prevents_multi_device_clobber_and_preserves_task(self):
        """Atomic /api/focus/advance lets only one device transition and preserves the active task."""
        n_res = self.client.post("/api/notes", json={"title": "Coin Project", "kind": "checklist"}, headers=self.headers)
        note_id = n_res.json()["id"]
        item_uuid = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Making the Coin Stacks"}, headers=self.headers).json()["items"][0]["uuid"]

        start_res = self.client.post("/api/focus/start", json={
            "session_type": "focus",
            "duration_min": 25,
            "note_id": note_id,
            "item_uuid": item_uuid,
            "notes": "Making the Coin Stacks",
            "reset_cycle": True,
        }, headers=self.headers)
        self.assertEqual(start_res.status_code, 200)
        sess_id = start_res.json()["session"]["id"]

        # Too early -> does not advance
        early = self.client.post("/api/focus/advance", json={"session_id": sess_id}, headers=self.headers)
        self.assertEqual(early.status_code, 200)
        self.assertFalse(early.json()["advanced"])
        self.assertTrue(early.json()["too_early"])

        # Simulate expiration on server
        execute("UPDATE focus_sessions SET target_end_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (sess_id,))

        # Device 1 advances
        adv1 = self.client.post("/api/focus/advance", json={
            "session_id": sess_id,
            "focus_min": 25,
            "break1_min": 5,
            "break2_min": 15,
            "long_break_interval": 4,
        }, headers=self.headers)
        self.assertEqual(adv1.status_code, 200)
        d1 = adv1.json()
        self.assertTrue(d1["advanced"])
        self.assertEqual(d1["next_type"], "short_break")
        self.assertEqual(d1["session"]["note_id"], note_id)
        self.assertEqual(d1["session"]["item_uuid"], item_uuid)
        self.assertEqual(d1["session"]["notes"], "Making the Coin Stacks")
        next_sess_id = d1["session"]["id"]

        # Device 2 wakes up late and tries to advance the SAME old session_id -> must NOT clobber next_sess_id!
        adv2 = self.client.post("/api/focus/advance", json={
            "session_id": sess_id,
            "focus_min": 25,
            "break1_min": 5,
            "break2_min": 15,
            "long_break_interval": 4,
        }, headers=self.headers)
        self.assertEqual(adv2.status_code, 200)
        d2 = adv2.json()
        self.assertFalse(d2["advanced"])
        self.assertTrue(d2["already_handled"])
        self.assertEqual(d2["session"]["id"], next_sess_id)
        self.assertEqual(d2["session"]["item_uuid"], item_uuid)

    def test_selected_target_sync_and_historical_assign_isolation(self):
        """PUT /api/focus/target syncs across devices; assigning past history does not clobber selected_target."""
        n_res = self.client.post("/api/notes", json={"title": "Work", "kind": "checklist"}, headers=self.headers)
        note_id = n_res.json()["id"]
        i1 = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Current Task"}, headers=self.headers).json()["items"][0]["uuid"]
        i2 = self.client.post(f"/api/notes/{note_id}/items", json={"text": "Old Task"}, headers=self.headers).json()["items"][1]["uuid"]

        # Create a completed historical session
        s_old = self.client.post("/api/focus/start", json={"duration_min": 10}, headers=self.headers).json()["session"]["id"]
        self.client.post("/api/focus/complete", json={"session_id": s_old, "actual_sec": 600}, headers=self.headers)

        # Select Current Task while idle
        t_res = self.client.put("/api/focus/target", json={
            "note_id": note_id,
            "item_uuid": i1,
            "text": "Current Task",
            "note_title": "Work",
            "type": "task",
        }, headers=self.headers)
        self.assertEqual(t_res.status_code, 200)

        active_res = self.client.get("/api/focus/active", headers=self.headers).json()
        self.assertEqual(active_res["selected_target"]["item_uuid"], i1)

        # Assign old completed session to Old Task -> selected_target must remain Current Task
        self.client.post("/api/focus/assign", json={
            "session_id": s_old,
            "note_id": note_id,
            "item_uuid": i2,
            "notes": "Old Task",
        }, headers=self.headers)
        active_after = self.client.get("/api/focus/active", headers=self.headers).json()
        self.assertEqual(active_after["selected_target"]["item_uuid"], i1)

        # Clear target
        self.client.put("/api/focus/target", json={"clear": True, "reset_cycle": True}, headers=self.headers)
        active_cleared = self.client.get("/api/focus/active", headers=self.headers).json()
        self.assertIsNone(active_cleared["selected_target"])

    def test_selected_preset_persists_and_survives_autocycle(self):
        """PUT /api/focus/preset persists Deep/Focus selection and stays intact across break transitions."""
        p_res = self.client.put("/api/focus/preset", json={
            "preset_key": "deep",
            "session_type": "focus",
            "duration_min": 50,
        }, headers=self.headers)
        self.assertEqual(p_res.status_code, 200)
        self.assertEqual(p_res.json()["selected_preset"]["preset_key"], "deep")
        self.assertEqual(p_res.json()["selected_preset"]["duration_min"], 50)

        active = self.client.get("/api/focus/active", headers=self.headers).json()
        self.assertEqual(active["selected_preset"]["preset_key"], "deep")
        self.assertEqual(active["selected_preset"]["duration_min"], 50)

        # Start a Deep 50m session
        start_res = self.client.post("/api/focus/start", json={
            "session_type": "focus",
            "duration_min": 50,
            "preset_key": "deep",
            "notes": "Deep work task",
            "reset_cycle": True,
        }, headers=self.headers)
        self.assertEqual(start_res.status_code, 200)
        sess_id = start_res.json()["session"]["id"]

        # Advance to break: selected_preset must still remain 'deep' (50m)
        execute("UPDATE focus_sessions SET target_end_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (sess_id,))
        adv = self.client.post("/api/focus/advance", json={
            "session_id": sess_id,
            "focus_min": 50,
            "break1_min": 5,
            "break2_min": 15,
            "long_break_interval": 4,
        }, headers=self.headers)
        self.assertEqual(adv.status_code, 200)
        self.assertEqual(adv.json()["next_type"], "short_break")

        after = self.client.get("/api/focus/active", headers=self.headers).json()
        self.assertEqual(after["selected_preset"]["preset_key"], "deep")
        self.assertEqual(after["selected_preset"]["duration_min"], 50)

if __name__ == "__main__":
    unittest.main()
