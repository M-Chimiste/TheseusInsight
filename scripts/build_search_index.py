"""Inspect or explicitly build the optional paper-vector index outside startup.

Run from the repository root: python -m scripts.build_search_index [--build].
The default only reports status. Builds use PostgreSQL's concurrent-index path.
"""
import argparse
import json
import os

import psycopg
from psycopg.rows import dict_row


INDEX_NAME = 'idx_papers_embedding_hnsw'


def index_state(conn):
    return conn.execute("""
        SELECT c.oid, i.indisvalid AS valid, i.indisready AS ready,
               i.indrelid = 'public.papers'::regclass AS on_papers,
               am.amname AS method, a.attname AS column_name,
               opc.opcname AS operator_class, i.indnatts AS columns,
               i.indpred IS NULL AND i.indexprs IS NULL AS unfiltered_column
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_index i ON i.indexrelid = c.oid
        LEFT JOIN pg_am am ON am.oid = c.relam
        LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
        LEFT JOIN pg_opclass opc ON opc.oid = i.indclass[0]
        WHERE n.nspname = 'public' AND c.relname = %s
    """, (INDEX_NAME,)).fetchone()


def validate_index(state):
    if not state or not (state['on_papers'] and state['method'] == 'hnsw'
                         and state['column_name'] == 'embedding'
                         and state['operator_class'] == 'vector_cosine_ops'
                         and state['columns'] == 1 and state['unfiltered_column']):
        raise RuntimeError('The expected index name has a different definition; inspect it before proceeding.')
    if not state['valid'] or not state['ready']:
        raise RuntimeError('The search index is incomplete or invalid. Check --status for an active build. '
                           'If no build is running, follow the recovery steps in docs/reliability.md.')


def build_index(conn):
    if not conn.autocommit:
        raise ValueError('Concurrent index creation requires an autocommit connection')
    # Serialize this maintenance command without waiting behind another invocation.
    locked = conn.execute("SELECT pg_try_advisory_lock(hashtextextended('theseus:search-index', 0)) AS locked").fetchone()['locked']
    if not locked:
        raise RuntimeError('Another search-index maintenance command is already running; use --status.')
    try:
        state = index_state(conn)
        if state:
            validate_index(state)
            print('Search index is already valid; nothing to build.', flush=True)
            return
        active = conn.execute("""
            SELECT pid FROM pg_stat_progress_create_index
            WHERE datid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND relid = 'public.papers'::regclass
        """).fetchall()
        if active:
            raise RuntimeError('A paper-index build is already active (possibly the old startup migration); '
                               'use --status and wait for it rather than starting another build.')
        # No startup transaction or application readiness gate surrounds this work.
        conn.execute("SET lock_timeout = '15s'")
        conn.execute("SET statement_timeout = 0")
        print('Building search index concurrently. This can take minutes or longer. '
              'Inspect progress in another terminal with --status; Ctrl-C cancels the build.', flush=True)
        conn.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_papers_embedding_hnsw '
                     'ON public.papers USING hnsw (embedding vector_cosine_ops)')
        validate_index(index_state(conn))
        print('Search index built and valid.', flush=True)
    finally:
        conn.execute("SELECT pg_advisory_unlock(hashtextextended('theseus:search-index', 0))")


def status(conn):
    progress = conn.execute("""
        SELECT pid, command, phase, blocks_done, blocks_total, tuples_done, tuples_total,
               pg_blocking_pids(pid) AS blocking_pids
        FROM pg_stat_progress_create_index
        WHERE datid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND relid = 'public.papers'::regclass
    """).fetchall()
    return {'index': index_state(conn), 'active_paper_index_builds': progress}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--build', action='store_true', help='Build the optional index concurrently; may take a long time.')
    actions.add_argument('--status', action='store_true', help='Report index validity and active build progress (default).')
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    dsn = os.environ.get('DATABASE_URL')
    if not dsn:
        parser.error('Set DATABASE_URL in the environment or .env')
    options = '' if args.build else '-c default_transaction_read_only=on -c statement_timeout=5000'
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=5,
                         application_name='theseus-search-index', options=options) as conn:
        if args.build:
            build_index(conn)
        else:
            print(json.dumps(status(conn), indent=2))


if __name__ == '__main__':
    main()
