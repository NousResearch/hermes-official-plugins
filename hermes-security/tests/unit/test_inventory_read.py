"""Reading a large inventory must not stall the other chats that share the interpreter."""
from contextlib import contextmanager
import json
import sqlite3

import pytest

from hermes_security.errors import NotFound, ValidationError
from hermes_security.store import SecurityStore, db


def stored(tmp_path, count):
    """A scan with ``count`` files, inserted out of path order, and those files in path order."""
    store = SecurityStore(tmp_path / str(count))
    files = [{'path': f'src/é "{i:05d}",\n.py', 'lines': i, 'note': '],[', 'nested': {'a': [None, 1.5, True]}}
             for i in range(count)]
    sid = store.create_scan(mode='standard', safety_level='static', options={}, inventory=files[::2] + files[1::2][::-1],
                            target={'root': '/repo', 'repoKey': 'repo', 'snapshotDigest': 'sha256:abc'})['scan_id']
    return store, sid, files


def watch_rows(store, monkeypatch, seen):
    """Call ``seen`` for every row sqlite hands to Python: each one releases and re-takes the GIL."""
    real = store._connection

    @contextmanager
    def connection():
        with real() as c:
            def factory(cursor, values):
                seen(cursor)
                return sqlite3.Row(cursor, values)
            c.row_factory = factory
            yield c
    monkeypatch.setattr(store, '_connection', connection)


def test_the_rows_python_steps_do_not_grow_with_the_file_count(tmp_path, monkeypatch):
    steps = {}
    for count in (5, 1500):
        store, sid, files = stored(tmp_path, count)
        rows = []
        watch_rows(store, monkeypatch, rows.append)
        assert store.inventory(sid) == files
        steps[count] = len(rows)
    assert steps[1500] == steps[5]


@pytest.mark.parametrize('count', [0, 1, 3, 4, 6, 7])
def test_every_page_matches_a_row_by_row_read_across_chunk_edges(tmp_path, monkeypatch, count):
    monkeypatch.setattr(db, 'INVENTORY_CHUNK', 3, raising=False)
    store, sid, files = stored(tmp_path, count)
    with store._connection() as c:
        assert files == [json.loads(r[0]) for r in c.execute(
            'SELECT data FROM inventory_files WHERE scan_id=? ORDER BY path', (sid,))]
    for offset in range(9):
        assert store.inventory(sid, offset=offset) == files[offset:]
        for limit in range(9):
            assert store.inventory(sid, limit=limit, offset=offset) == files[offset:offset + limit]


def test_all_chunks_come_from_one_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'INVENTORY_CHUNK', 3, raising=False)
    store, sid, files = stored(tmp_path, 7)
    writer = SecurityStore(store.data_dir)
    reads = []

    def remove_the_files_after_the_first_chunk(cursor):
        if len(cursor.description) == 1:   # not the scan row
            reads.append(cursor)
            if len(reads) == 1:
                with writer.transaction() as c:
                    c.execute('DELETE FROM inventory_files WHERE scan_id=?', (sid,))
    watch_rows(store, monkeypatch, remove_the_files_after_the_first_chunk)
    assert store.inventory(sid) == files
    assert writer.inventory(sid) == []


def test_unknown_scans_and_bad_pages_are_still_refused(tmp_path):
    store, sid, _ = stored(tmp_path, 1)
    with pytest.raises(NotFound):
        store.inventory('scan_missing')
    for page in ({'limit': -1}, {'limit': True}, {'offset': -1}, {'offset': None}):
        with pytest.raises(ValidationError):
            store.inventory(sid, **page)
