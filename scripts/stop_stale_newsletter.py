"""Run from the checkout with venv/bin/python -m scripts.stop_stale_newsletter."""
import os

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from theseus_insight.data_access.runtime import close_dispatch


NEWSLETTER_TYPES = ["newsletter", "custom_newsletter", "profile_newsletter", "custom_newsletter_run"]


def stop_run(conn, task_id):
    """Serialize against the dispatch worker, then retire the selected run atomically."""
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '3s'")
        lock = conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
                            ("task:" + task_id,)).fetchone()
        if not lock["acquired"]:
            return "A worker is executing this run. Stop its Theseus worker, then rerun this command."
        task = conn.execute("""
            SELECT t.status, d.status AS dispatch FROM tasks t JOIN task_dispatch d USING (task_id)
            WHERE task_id = %s AND t.task_type = ANY(%s) FOR UPDATE OF t, d
        """, (task_id, NEWSLETTER_TYPES)).fetchone()
        if not task or task["status"] not in ("pending", "processing") or task["dispatch"] not in ("pending", "leased"):
            return "This run is no longer queued for recovery."
        close_dispatch(conn, task_id, "Task aborted by user", step="aborted")
    return f"Stopped {task_id}. Its dispatch is closed."


def main():
    load_dotenv()
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, autocommit=True,
                         connect_timeout=5) as conn:
        failed = conn.execute("""
            SELECT task_id, end_time, error FROM tasks WHERE task_type = ANY(%s) AND status='failed'
            ORDER BY end_time DESC NULLS LAST LIMIT 1
        """, (NEWSLETTER_TYPES,)).fetchone()
        if failed:
            print(f"Last failed newsletter: {failed['task_id']}  {failed['end_time']}  {failed['error'] or ''}")
        for row in conn.execute("SELECT name, frequency FROM scheduled_tasks WHERE task_type='newsletter' AND is_enabled"):
            print(f"Enabled newsletter schedule: {row['name']} ({row['frequency']}). Manage it in Settings > Scheduled Tasks.")
        runs = conn.execute("""
            SELECT t.task_id, t.start_time, t.current_step, d.attempts,
                   d.updated_at, d.status AS dispatch
            FROM tasks t JOIN task_dispatch d USING (task_id)
            WHERE t.task_type = ANY(%s) AND t.status IN ('pending','processing')
              AND d.status IN ('pending','leased') ORDER BY t.start_time
        """, (NEWSLETTER_TYPES,)).fetchall()
        if not runs:
            print("No newsletter runs are queued for recovery.")
            return
        for index, run in enumerate(runs, 1):
            print(f"{index}. {run['task_id']}  started {run['start_time']:%Y-%m-%d %H:%M %Z}  "
                  f"{run['dispatch']}  attempts={run['attempts']}  stage={run['current_step']}  "
                  f"last dispatch update {run['updated_at']:%Y-%m-%d %H:%M %Z}")
        choice = input("Number of the newsletter to stop (Enter to quit): ").strip()
        if choice:
            if not choice.isdecimal() or not 1 <= int(choice) <= len(runs):
                raise SystemExit("Invalid selection.")
            print(stop_run(conn, runs[int(choice) - 1]["task_id"]))


if __name__ == "__main__":
    main()
