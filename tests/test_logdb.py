"""Tests for phc.extensions.logdb.logdb: the CSV-backed, in-memory-buffered
LogDb storage engine (in isolation from the extension/task-wiring layer)."""

import logging
import math

import pytest

from phc.extensions.logdb.logdb import LogDb


def _csv_path(tmp_path):
    return tmp_path / "log.csv"


@pytest.fixture
def logdb_log(caplog):
    """caplog, but attached directly to the "phc.logdb" logger, bypassing
    propagate=False set by configure_logging() (invoked via load_system()
    in other tests in this session) -- see tests/test_task.py's task_log
    fixture for the same pattern."""
    logdb_logger = logging.getLogger("phc.logdb")
    logdb_logger.addHandler(caplog.handler)
    logdb_logger.setLevel(logging.WARNING)
    try:
        with caplog.at_level("WARNING", logger="phc.logdb"):
            yield caplog
    finally:
        logdb_logger.removeHandler(caplog.handler)


# ---------- construction validation ----------

def test_duplicate_labels_raise():
    with pytest.raises(ValueError):
        LogDb("unused.csv", ["a", "a"])


def test_comma_in_label_raises():
    with pytest.raises(ValueError):
        LogDb("unused.csv", ["a,b"])


# ---------- basic log() / CSV content ----------

def test_first_row_is_always_full(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "b": 2.0})
    db.close()
    lines = path.read_text().splitlines()
    assert lines[2] == "F,1,1,2"


def test_unchanged_value_is_blank_in_delta_row(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "b": 2.0})
    db.log(2.0, {"a": 1.0, "b": 3.0})
    db.close()
    lines = path.read_text().splitlines()
    assert lines[3] == "D,2,,3"


def test_missing_value_written_as_nan_transition(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "b": 2.0})
    db.log(2.0, {"a": 1.0})  # b missing this sample
    db.close()
    lines = path.read_text().splitlines()
    assert lines[3] == "D,2,,nan"


def test_still_missing_value_stays_blank(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0})
    db.log(2.0, {"a": 1.0})
    db.close()
    lines = path.read_text().splitlines()
    assert lines[2] == "F,1,1,nan"
    assert lines[3] == "D,2,,"


def test_full_vector_row_recurs_every_interval(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=3)
    for i in range(6):
        db.log(float(i), {"a": float(i)})
    db.close()
    markers = [line.split(",")[0] for line in path.read_text().splitlines()[2:]]
    assert markers == ["F", "D", "D", "F", "D", "D"]


def test_unknown_label_is_ignored_with_warning(tmp_path, logdb_log):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "bogus": 5.0})
    db.close()
    assert "bogus" in logdb_log.text
    assert db.get_at(1.0) == {"time": 1.0, "a": 1.0}


# ---------- retention trim ----------

def test_max_records_trims_oldest(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], max_records=3)
    for i in range(10):
        db.log(float(i), {"a": float(i)})
    assert len(db) <= 3 * 1.1
    assert db.get_range(0, 100)[0]["time"] >= 6.0
    db.close()


def test_max_age_trims_older_than_window(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], max_age=10.0)
    for i in range(30):
        db.log(float(i), {"a": float(i)})
    kept_times = [row["time"] for row in db.get_range(0, 100)]
    assert min(kept_times) >= 29.0 - 10.0 * 1.1
    db.close()


# ---------- query API ----------

def test_get_at_empty_store_returns_none(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"])
    assert db.get_at(1.0) is None
    db.close()


def test_get_at_returns_nearest_record(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0})
    db.log(5.0, {"a": 5.0})
    assert db.get_at(2.0) == {"time": 1.0, "a": 1.0}
    assert db.get_at(4.0) == {"time": 5.0, "a": 5.0}
    db.close()


def test_get_range_restricts_to_requested_labels(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "b": 2.0})
    rows = db.get_range(0, 10, labels=["a"])
    assert rows == [{"time": 1.0, "a": 1.0}]
    db.close()


# ---------- get_decimated ----------

def _seed(db, now, count):
    """Log `count` samples, 1 second apart, ending exactly at `now`, with
    value == the sample's index (0 = oldest)."""
    for i in range(count):
        db.log(now - (count - 1 - i), {"a": float(i)})


def test_get_decimated_empty_store_returns_empty_list(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"])
    assert db.get_decimated(now=1000.0) == []
    db.close()


def test_get_decimated_no_tiers_matches_get_range(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 5)
    assert db.get_decimated(now=now) == db.get_range(0, now)
    assert db.get_decimated(decimation=[], now=now) == db.get_range(0, now)
    db.close()


def test_get_decimated_single_tier_groups_older_samples(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 20)  # values 0..19, times now-19..now
    # Strictly-older-than-10s samples (indexes 0..8, ages 19..11) grouped
    # in 4s; the rest (indexes 9..19, ages 10..0) ungrouped.
    rows = db.get_decimated(decimation=[(10, 4)], now=now)
    assert [r["a"] for r in rows] == [1.5, 5.5, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0,
                                       14.0, 15.0, 16.0, 17.0, 18.0, 19.0]
    # Groups restart cleanly at the tier boundary and are timestamped by
    # their own last (most recent) sample.
    assert rows[0]["time"] == now - 16  # group [0..3], last index 3
    assert rows[2]["time"] == now - 11  # group [8..8] (boundary-truncated)
    db.close()


def test_get_decimated_multiple_tiers_restart_at_each_boundary(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 20)
    rows = db.get_decimated(decimation=[(15, 5), (8, 2)], now=now)
    assert [r["a"] for r in rows] == [1.5, 4.5, 6.5, 8.5, 10.0, 11.0, 12.0, 13.0,
                                       14.0, 15.0, 16.0, 17.0, 18.0, 19.0]
    db.close()


def test_get_decimated_skips_nan_when_averaging(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    db.log(1.0, {"a": 10.0})
    db.log(2.0, {})  # "a" unlogged this sample -> NaN
    db.log(3.0, {"a": 20.0})
    db.log(4.0, {})
    # now=10.0, well after the last sample, so all four are "old" (age >
    # 0.5s) and land in a single group -- unlike a request-time `now`
    # exactly at the last sample's own timestamp, which would leave that
    # one sample in its own trailing, ungrouped (factor 1) section.
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10.0)
    assert len(rows) == 1
    assert rows[0]["a"] == 15.0  # average of 10.0, 20.0 -- the two NaNs skipped
    assert rows[0]["time"] == 4.0  # group's last (most recent) timestamp
    db.close()


def test_get_decimated_all_nan_group_emits_nan(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 2.0
    db.log(now - 1, {})
    db.log(now, {})
    rows = db.get_decimated(now=now)
    assert all(math.isnan(r["a"]) for r in rows)
    db.close()


def test_get_decimated_drops_unknown_labels_without_keyerror(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1.0
    db.log(now, {"a": 1.0})
    rows = db.get_decimated(labels=["a", "bogus"], now=now)
    assert rows == [{"time": now, "a": 1.0}]
    db.close()


def test_get_decimated_zero_and_negative_factor_tiers_are_ignored(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 5)
    rows = db.get_decimated(decimation=[(2, 0), (2, -3), (2, 1)], now=now)
    assert rows == db.get_range(0, now)
    db.close()


# ---------- get_decimated: per-label aggregation ----------

def test_get_decimated_without_aggregations_still_averages(tmp_path):
    """The default must stay averaging -- every pre-existing caller and
    test depends on it."""
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 4)  # values 0..3
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0)
    assert [r["a"] for r in rows] == [1.5]
    db.close()


def test_get_decimated_max_aggregation_takes_group_maximum(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    # A bool column: on only briefly, in the middle of the group.
    for t, v in enumerate([0.0, 0.0, 1.0, 0.0]):
        db.log(1.0 + t, {"a": v})
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"a": "max"})
    # The brief "on" survives the bucket rather than being diluted to 0.25.
    assert [r["a"] for r in rows] == [1.0]
    db.close()


def test_get_decimated_min_aggregation_takes_group_minimum(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    for t, v in enumerate([1.0, 1.0, 0.0, 1.0]):
        db.log(1.0 + t, {"a": v})
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"a": "min"})
    assert [r["a"] for r in rows] == [0.0]
    db.close()


def test_get_decimated_all_zero_group_is_zero_not_nan(tmp_path):
    """0.0 is a real value, not "no data" -- the all-off bucket of a bool
    series must read off, not blank."""
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    for t in range(4):
        db.log(1.0 + t, {"a": 0.0})
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"a": "max"})
    assert [r["a"] for r in rows] == [0.0]
    db.close()


def test_get_decimated_mixed_aggregations_per_label(tmp_path):
    """One call, different reductions per column -- a graph panel mixes a
    bool series with numeric ones."""
    db = LogDb(_csv_path(tmp_path), ["flag", "power"], full_vector_interval=100)
    for t, (flag, power) in enumerate([(0.0, 10.0), (1.0, 20.0),
                                        (0.0, 30.0), (0.0, 40.0)]):
        db.log(1.0 + t, {"flag": flag, "power": power})
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"flag": "max"})
    assert len(rows) == 1
    assert rows[0]["flag"] == 1.0   # max
    assert rows[0]["power"] == 25.0  # avg -- unlisted labels default to it
    db.close()


def test_get_decimated_max_skips_nan_and_all_nan_group_emits_nan(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0})           # b: no data
    db.log(2.0, {})                    # both: no data
    db.log(3.0, {"a": 0.0})
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"a": "max", "b": "max"})
    assert len(rows) == 1
    assert rows[0]["a"] == 1.0            # the NaN is skipped, not treated as 0
    assert math.isnan(rows[0]["b"])        # nothing but NaNs -> NaN, as with avg
    db.close()


def test_get_decimated_aggregation_for_unknown_label_is_ignored(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    now = 1000.0
    _seed(db, now, 4)
    rows = db.get_decimated(decimation=[(0.5, 4)], now=10_000.0,
                             aggregations={"a": "max", "bogus": "min"})
    assert [r["a"] for r in rows] == [3.0]
    db.close()


def test_get_decimated_rejects_invalid_aggregation_mode(tmp_path):
    db = LogDb(_csv_path(tmp_path), ["a"], full_vector_interval=100)
    _seed(db, 1000.0, 4)
    with pytest.raises(ValueError):
        db.get_decimated(aggregations={"a": "mean"})
    db.close()


# ---------- restore ----------

def test_restore_round_trip(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=3)
    for i in range(7):
        db.log(float(i), {"a": float(i), "b": float(i) * 2})
    db.close()

    db2 = LogDb(path, ["a", "b"], full_vector_interval=3)
    assert len(db2) == 7
    rows = db2.get_range(0, 100)
    assert [r["time"] for r in rows] == [float(i) for i in range(7)]
    assert [r["a"] for r in rows] == [float(i) for i in range(7)]
    assert [r["b"] for r in rows] == [float(i) * 2 for i in range(7)]
    db2.close()


def test_restore_honors_max_records(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=5, max_records=1000)
    for i in range(50):
        db.log(float(i), {"a": float(i)})
    db.close()

    db2 = LogDb(path, ["a"], full_vector_interval=5, max_records=10)
    rows = db2.get_range(0, 1000)
    assert len(rows) <= 10 * 1.1
    assert rows[-1]["time"] == 49.0
    db2.close()


def test_restore_across_forced_multi_chunk_backward_read(tmp_path, monkeypatch):
    import phc.extensions.logdb.logdb as logdb_module
    monkeypatch.setattr(logdb_module, "_INITIAL_CHUNK_SIZE", 64)

    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=10, max_records=25)
    for i in range(100):
        db.log(float(i), {"a": float(i)})
    db.close()

    db2 = LogDb(path, ["a"], full_vector_interval=10, max_records=25)
    rows = db2.get_range(0, 1000)
    assert len(rows) <= 25 * 1.1
    assert rows[-1]["time"] == 99.0
    assert rows[-1]["a"] == 99.0
    db2.close()


def test_restore_honors_max_age_across_multi_chunk_backward_read(tmp_path, monkeypatch):
    # Regression: the backward scan stopped at its first chunk whenever
    # that chunk's anchor was younger than max_age, restoring only it.
    import phc.extensions.logdb.logdb as logdb_module
    monkeypatch.setattr(logdb_module, "_INITIAL_CHUNK_SIZE", 64)
    monkeypatch.setattr(logdb_module.time, "time", lambda: 1000.0)

    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=10)
    for t in range(900, 1001):
        db.log(float(t), {"a": float(t)})
    db.close()

    db2 = LogDb(path, ["a"], full_vector_interval=10, max_age=50.0)
    rows = db2.get_range(0, 2000)
    assert [r["time"] for r in rows] == [float(t) for t in range(950, 1001)]
    assert rows[0]["a"] == 950.0
    db2.close()


def test_restore_carries_forward_unchanged_values_across_delta_rows(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a", "b"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0, "b": 2.0})
    db.log(2.0, {"a": 1.0, "b": 3.0})  # a unchanged
    db.log(3.0, {"a": 1.0, "b": 3.0})  # both unchanged
    db.close()

    db2 = LogDb(path, ["a", "b"], full_vector_interval=100)
    rows = db2.get_range(0, 100)
    assert [r["a"] for r in rows] == [1.0, 1.0, 1.0]
    assert [r["b"] for r in rows] == [2.0, 3.0, 3.0]
    db2.close()


def test_restore_peak_memory_stays_near_the_restored_arrays(tmp_path):
    # Regression: replay used to snapshot a dict per row before filling
    # the arrays, peaking at several times their size.
    import tracemalloc

    labels = [f"dev{i}/ep" for i in range(50)]
    path = _csv_path(tmp_path)
    db = LogDb(path, labels)
    values = dict.fromkeys(labels, 0.0)
    for i in range(2000):
        values[labels[i % 50]] = float(i)
        db.log(float(i), values)
    db.close()

    tracemalloc.start()
    try:
        db2 = LogDb(path, labels)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    arrays = 2000 * (len(labels) + 1) * 8
    assert len(db2) == 2000
    assert peak < 2 * arrays
    db2.close()


def test_restore_with_no_data_rows_yields_empty_store(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"])
    db.close()

    db2 = LogDb(path, ["a"])
    assert len(db2) == 0
    db2.close()


@pytest.mark.parametrize("tail", [b"\0" * 76, b"D,3,", b"D,3,5\0\0\0"],
                         ids=["nul-bytes", "partial-row", "partial-row-and-nul-bytes"])
def test_restore_truncates_torn_tail_and_appends_cleanly(tmp_path, logdb_log, tail):
    # A power loss while appending leaves NULs (size persisted, data not)
    # or a partial row; rows logged afterwards must stay parsable.
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"])
    db.log(1.0, {"a": 1.0})
    db.log(2.0, {"a": 2.0})
    db.close()
    intact = path.read_bytes()
    with open(path, "ab") as f:
        f.write(tail)

    db2 = LogDb(path, ["a"])
    assert path.read_bytes() == intact
    assert "incomplete last row" in logdb_log.text
    db2.log(3.0, {"a": 3.0})
    db2.close()
    assert path.read_bytes().startswith(intact)
    assert b"\0" not in path.read_bytes()

    db3 = LogDb(path, ["a"])
    assert [r["a"] for r in db3.get_range(0, 100)] == [1.0, 2.0, 3.0]
    db3.close()


def test_restore_torn_tail_without_any_complete_row_keeps_header(tmp_path):
    path = _csv_path(tmp_path)
    LogDb(path, ["a"]).close()
    header = path.read_bytes()
    with open(path, "ab") as f:
        f.write(b"F,1,")

    db = LogDb(path, ["a"])
    assert len(db) == 0
    assert path.read_bytes() == header
    db.close()


def test_restore_skips_malformed_rows(tmp_path, logdb_log):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"])
    db.log(1.0, {"a": 1.0})
    db.close()
    with open(path, "ab") as f:
        f.write(b"\0\0\0\0\nD,2,x\nD,3,3\n")

    db2 = LogDb(path, ["a"])
    assert [r["time"] for r in db2.get_range(0, 100)] == [1.0, 3.0]
    assert "skipped 2 malformed row(s)" in logdb_log.text
    db2.close()


# ---------- header growth ----------

def test_header_growth_fits_in_reserved_padding(tmp_path):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=100)
    db.log(1.0, {"a": 1.0})
    db.log(2.0, {"a": 2.0})
    db.close()

    db2 = LogDb(path, ["a", "b"], full_vector_interval=100)
    db2.log(3.0, {"a": 3.0, "b": 9.0})
    db2.close()

    db3 = LogDb(path, ["a", "b"], full_vector_interval=100)
    assert db3.labels == ["a", "b"]
    rows = db3.get_range(0, 100)
    assert rows[0]["time"] == 1.0 and rows[0]["a"] == 1.0 and math.isnan(rows[0]["b"])
    assert rows[-1] == {"time": 3.0, "a": 3.0, "b": 9.0}
    db3.close()


def test_header_growth_padding_exhausted_sacrifices_leading_records(tmp_path, logdb_log):
    path = _csv_path(tmp_path)
    db = LogDb(path, ["a"], full_vector_interval=100, header_reserve_bytes=20)
    for i in range(5):
        db.log(float(i), {"a": float(i)})
    db.close()

    long_label = "a_very_long_label_name_that_will_not_fit_in_the_reserved_padding_space"
    db2 = LogDb(path, ["a", long_label], full_vector_interval=100, header_reserve_bytes=20)
    assert "sacrificed" in logdb_log.text
    assert db2.labels == ["a", long_label]
    # every original record was consumed to make room -- the file had no
    # data left over big enough to survive as its own valid (F-anchored) row
    assert len(db2) == 0
    db2.close()

    # header itself is intact and further writes work normally
    db2b = LogDb(path, ["a", long_label], full_vector_interval=100, header_reserve_bytes=20)
    db2b.log(10.0, {"a": 10.0, long_label: 1.0})
    db2b.close()
    db3 = LogDb(path, ["a", long_label], full_vector_interval=100, header_reserve_bytes=20)
    assert db3.get_range(0, 100) == [{"time": 10.0, "a": 10.0, long_label: 1.0}]
    db3.close()


def test_unrecognized_header_rotates_and_starts_fresh(tmp_path):
    path = _csv_path(tmp_path)
    path.write_text("not,a,valid,logdb,header\ngarbage\n")
    db = LogDb(path, ["a"])
    db.close()
    assert len(db) == 0
    backups = list(tmp_path.glob("log.csv.*.bak"))
    assert len(backups) == 1
