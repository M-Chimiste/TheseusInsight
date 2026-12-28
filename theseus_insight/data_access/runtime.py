"""Durable dispatch; session locks prevent concurrent execution after lease expiry."""
from contextlib import contextmanager
import json
from ..db import get_cursor, get_connection


def close_dispatch(conn, task_id, reason, *, step):
    """Retire a task inside the caller's transaction while it holds the worker lock."""
    conn.execute("""UPDATE task_dispatch SET status='done', owner=NULL, lease_until=NULL, updated_at=now()
                    WHERE task_id=%s""", (task_id,))
    conn.execute("""UPDATE tasks SET status='failed', current_step=%s, end_time=now(),
                    message=%s, error=%s WHERE task_id=%s""", (step, reason, reason, task_id))
    if step == "aborted":
        conn.execute("""UPDATE processing_jobs SET status='cancelled', completed_at=now(), error_message=%s
                        WHERE configuration->>'task_id'=%s AND status IN ('pending','running','paused')""",
                     (reason, task_id))
    else:
        conn.execute("""UPDATE processing_jobs SET status='paused', error_message=%s
                        WHERE configuration->>'task_id'=%s AND status IN ('pending','running')""", (reason, task_id))
    conn.execute("""INSERT INTO logs(task_id,status) VALUES(%s,%s)
                    ON CONFLICT(task_id) DO UPDATE SET status=EXCLUDED.status""", (task_id, reason))
    conn.execute("""INSERT INTO task_stage_events(task_id,stage,status,details)
                    VALUES(%s,'dispatch',%s,%s)""", (task_id, step, json.dumps({"reason": reason})))


def _claim_or_cancel(conn, task_id, owner):
    from ..pipeline.checkpoint_files import FILE_HANDLERS, NEWSLETTERS, recovery_checkpoint_status

    with conn.transaction():
        candidate = conn.execute("""
            SELECT d.handler, d.status, t.status AS task_status, t.current_step,
                   d.updated_at <= now() - interval '4 hours' AS old_pending
            FROM task_dispatch d JOIN tasks t USING (task_id)
            WHERE d.task_id=%s AND (d.status='pending' OR (d.status='leased' AND d.lease_until < now()))
            FOR UPDATE OF d,t
        """, (task_id,)).fetchone()
        if not candidate:
            return None
        interrupted = candidate["status"] == "leased"
        retrying = candidate["current_step"] == "resuming_from_checkpoint"
        # A long queue is normal for batch work. Only newsletters go stale before
        # their first attempt. Fileless handlers retain their existing retry rules.
        handler = candidate["handler"]
        stale_newsletter = handler in NEWSLETTERS and candidate["old_pending"]
        needs_checkpoint = handler in FILE_HANDLERS and (interrupted or retrying or stale_newsletter)
        if candidate["task_status"] in {"pending", "processing"} and needs_checkpoint:
            checkpoint = recovery_checkpoint_status(conn, task_id, candidate["handler"])
            if checkpoint == "missing":
                state = "Worker lease expired" if interrupted else "Queued for at least four hours"
                if retrying:
                    state = "Retry stopped"
                close_dispatch(conn, task_id, f"{state}. Automatically canceled because no checkpoint file was found.",
                               step="aborted")
                return None
            if checkpoint == "review":
                close_dispatch(conn, task_id, "Saved newsletter stages require review because the checkpoint manifest "
                               "is missing, invalid, or belongs to another job.", step="recovery_review")
                return None
        claim = conn.execute("""
            UPDATE task_dispatch SET status='leased', owner=%s, lease_until=now()+interval '60 seconds',
                   attempts=attempts+1, updated_at=now() WHERE task_id=%s RETURNING *
        """, (owner, task_id)).fetchone()
        claim["requires_checkpoint"] = needs_checkpoint
        return claim


class DispatchRepository:
    @staticmethod
    def enqueue(task_id, handler, queue):
        with get_cursor() as cur:
            cur.execute("""INSERT INTO task_dispatch(task_id, handler, queue)
                VALUES (%s,%s,%s) ON CONFLICT(task_id) DO NOTHING""", (task_id, handler, queue))

    @staticmethod
    def candidates(queue):
        with get_cursor() as cur:
            cur.execute("""SELECT task_id FROM task_dispatch WHERE queue=%s AND
                (status='pending' OR (status='leased' AND lease_until < now()))
                ORDER BY created_at LIMIT 20""", (queue,))
            return [row['task_id'] for row in cur.fetchall()]

    @staticmethod
    @contextmanager
    def claim(task_id, owner):
        # Keep a dedicated connection (and lock) for the entire handler lifetime.
        # A lease expiry alone never allows concurrent execution.
        with get_connection(autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired", ('task:' + task_id,))
                acquired = cur.fetchone()['acquired']
                conn.commit()
                if not acquired:
                    yield None
                    return
                try:
                    yield _claim_or_cancel(conn, task_id, owner)
                finally:
                    cur.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", ('task:' + task_id,))
                    conn.commit()

    @staticmethod
    def cancel_owned(task_id, owner, reason):
        with get_connection(autocommit=True) as conn, conn.transaction():
            owned = conn.execute("""SELECT task_id FROM task_dispatch WHERE task_id=%s AND owner=%s
                                    AND status='leased' FOR UPDATE""", (task_id, owner)).fetchone()
            if not owned:
                raise RuntimeError('Task lease ownership lost')
            close_dispatch(conn, task_id, reason, step="aborted")

    @staticmethod
    def renew(task_id, owner):
        with get_cursor() as cur:
            cur.execute("""UPDATE task_dispatch SET lease_until=now()+interval '60 seconds', updated_at=now()
                WHERE task_id=%s AND owner=%s AND status='leased'""", (task_id, owner))
            if cur.rowcount != 1:
                raise RuntimeError('Task lease ownership lost')

    @staticmethod
    def finish(task_id, owner):
        with get_cursor() as cur:
            cur.execute("""UPDATE task_dispatch SET status='done', lease_until=NULL, updated_at=now()
                WHERE task_id=%s AND owner=%s""", (task_id, owner))

    @staticmethod
    def retry(task_id):
        from ..pipeline.checkpoint_files import FILE_HANDLERS, recovery_checkpoint_status
        with get_connection(autocommit=True) as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("""SELECT d.handler FROM task_dispatch d JOIN tasks t USING (task_id)
                           WHERE d.task_id=%s AND d.status='done' AND t.status='failed' FOR UPDATE OF d,t""", (task_id,))
            task = cur.fetchone()
            if not task:
                raise ValueError('Only a failed task with closed dispatch can be retried')
            step = 'queued'
            if task['handler'] in FILE_HANDLERS:
                if recovery_checkpoint_status(conn, task_id, task['handler']) != "ready":
                    raise ValueError('This run has no usable checkpoint files. Start a new run.')
                step = 'resuming_from_checkpoint'
            cur.execute("""UPDATE task_dispatch SET status='pending', owner=NULL, lease_until=NULL, attempts=0, updated_at=now()
                WHERE task_id=%s""", (task_id,))
            cur.execute("""UPDATE tasks SET status='pending', current_step=%s, message='Queued for retry',
                          error=NULL, end_time=NULL WHERE task_id=%s""", (step, task_id))


class DeliveryRepository:
    @staticmethod
    def begin(key, task_id):
        with get_cursor() as cur:
            cur.execute("""INSERT INTO delivery_receipts(delivery_key, task_id, status)
                VALUES(%s,%s,'sending') ON CONFLICT(delivery_key) DO UPDATE
                SET status='sending', updated_at=now() WHERE delivery_receipts.status='retry'
                RETURNING status""", (key, task_id))
            if cur.fetchone():
                return True
            cur.execute("SELECT status FROM delivery_receipts WHERE delivery_key=%s", (key,))
            if cur.fetchone()['status'] == 'sent':
                return False
            raise RuntimeError('Email delivery is uncertain; review delivery receipts before explicitly retrying')

    @staticmethod
    def finish(key, status):
        with get_cursor() as cur:
            cur.execute("UPDATE delivery_receipts SET status=%s, updated_at=now() WHERE delivery_key=%s", (status, key))


def record_event(task_id, stage, status, duration_ms=None, error_type=None, details=None):
    with get_cursor() as cur:
        cur.execute("""INSERT INTO task_stage_events(task_id,stage,status,duration_ms,error_type,details)
            VALUES(%s,%s,%s,%s,%s,%s)""", (task_id, stage, status, duration_ms, error_type, json.dumps(details or {})))
