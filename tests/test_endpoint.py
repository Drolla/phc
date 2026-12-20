"""Tests for phc.core.endpoint: the two-phase set/update_state state model."""

import pytest

from phc.core.endpoint import Endpoint


def test_initial_state_is_none():
    ep = Endpoint("state")
    assert ep.get() is None
    assert ep.get_event() is None
    assert ep.get_update_time() == 0.0


def test_set_does_not_apply_until_update_state():
    ep = Endpoint("state")
    ep.set("on")
    assert ep.get() is None
    ep.update_state()
    assert ep.get() == "on"


def test_event_fires_on_new_valid_value():
    ep = Endpoint("state")
    ep.set("on")
    ep.update_state()
    assert ep.get_event() == "on"


def test_event_clears_next_cycle_if_unchanged():
    ep = Endpoint("state")
    ep.set("on")
    ep.update_state()
    ep.set("on")
    ep.update_state()
    assert ep.get_event() is None
    assert ep.get() == "on"


def test_event_fires_again_when_value_changes():
    ep = Endpoint("state")
    ep.set("on")
    ep.update_state()
    ep.set("off")
    ep.update_state()
    assert ep.get_event() == "off"
    assert ep.get() == "off"


def test_none_or_empty_string_does_not_produce_event_but_still_updates_state():
    ep = Endpoint("state")
    ep.set("on")
    ep.update_state()
    ep.set("")
    ep.update_state()
    assert ep.get_event() is None
    assert ep.get() == ""


def test_update_time_advances_on_change_only():
    ep = Endpoint("state")
    ep.set("on")
    ep.update_state()
    t1 = ep.get_update_time()
    assert t1 > 0.0
    ep.set("on")
    ep.update_state()
    assert ep.get_update_time() == t1


def test_last_valid_state_is_none_before_any_value():
    ep = Endpoint("state")
    assert ep.get_last_valid_state() is None


def test_last_valid_state_tracks_get_event():
    ep = Endpoint("state")
    ep.set(5)
    ep.update_state()
    assert ep.get_last_valid_state() == 5
    assert ep.get_event() == 5


def test_last_valid_state_holds_through_none_then_matches_state_with_no_event():
    ep = Endpoint("state")
    ep.set(5)
    ep.update_state()
    ep.set(None)
    ep.update_state()
    assert ep.get() is None
    assert ep.get_event() is None
    assert ep.get_last_valid_state() == 5
    ep.set(5)
    ep.update_state()
    assert ep.get() == 5
    assert ep.get_event() is None
    assert ep.get_last_valid_state() == 5


def test_state_property_matches_get_set():
    ep = Endpoint("state")
    ep.state = "on"
    ep.update_state()
    assert ep.state == "on"
    assert ep.event == "on"


def test_last_valid_state_property_matches_getter():
    ep = Endpoint("state")
    ep.state = "on"
    ep.update_state()
    assert ep.last_valid_state == "on"


def test_writable_readable_and_params_defaults():
    ep = Endpoint("state")
    assert ep.readable is True
    assert ep.writable is False
    assert ep.params == {}

    ep2 = Endpoint("temp", readable=True, writable=False, params={"column": "tre200s0"})
    assert ep2.params == {"column": "tre200s0"}


# ---------- type / unit / values ----------

def test_type_unit_values_default_to_none():
    ep = Endpoint("state")
    assert ep.value_type is None
    assert ep.unit is None
    assert ep.values is None


def test_invalid_type_raises():
    with pytest.raises(ValueError):
        Endpoint("state", value_type="bogus")


def test_min_max_default_to_none():
    ep = Endpoint("state")
    assert ep.min is None
    assert ep.max is None


def test_min_max_stored_independent_of_value_type():
    ep = Endpoint("state", min=0, max=100)
    assert ep.min == 0
    assert ep.max == 100


def test_min_greater_than_max_raises():
    with pytest.raises(ValueError):
        Endpoint("state", value_type="int", min=10, max=0)


def test_min_or_max_alone_is_allowed():
    ep = Endpoint("state", value_type="int", min=0)
    assert ep.min == 0
    assert ep.max is None


def test_untyped_to_text_and_from_text_pass_through():
    ep = Endpoint("state")
    ep.set("off")
    ep.update_state()
    assert ep.to_text() == "off"
    assert ep.from_text("off") == "off"
    assert ep.from_text(1) == 1


def test_to_text_returns_empty_string_for_none():
    ep = Endpoint("state")
    assert ep.get() is None
    assert ep.to_text() == ""


def test_numeric_to_text_appends_unit():
    ep = Endpoint("temperature", value_type="float", unit="°C")
    ep.set(23.4)
    ep.update_state()
    assert ep.to_text() == "23.4 °C"


def test_numeric_from_text_strips_unit_and_coerces():
    ep = Endpoint("temperature", value_type="float", unit="°C")
    assert ep.from_text("23.4 °C") == 23.4
    assert ep.from_text("23.4") == 23.4


def test_int_from_text_coerces():
    ep = Endpoint("count", value_type="int")
    assert ep.from_text("42") == 42


# ---------- format ----------

def test_float_format_defaults_to_one_decimal():
    ep = Endpoint("temperature", value_type="float")
    assert ep.format == ".1f"
    ep.set(3.140000000000001)
    ep.update_state()
    assert ep.to_text() == "3.1"


def test_float_format_rounds_rather_than_truncates():
    ep = Endpoint("temperature", value_type="float")
    ep.set(3.98)
    ep.update_state()
    assert ep.to_text() == "4.0"


def test_non_float_value_types_default_to_no_format():
    assert Endpoint("count", value_type="int").format is None
    assert Endpoint("flag", value_type="bool").format is None
    assert Endpoint("state").format is None


def test_explicit_format_overrides_float_default():
    ep = Endpoint("temperature", value_type="float", format=".2f")
    ep.set(3.14159)
    ep.update_state()
    assert ep.to_text() == "3.14"


def test_empty_string_format_opts_out_of_rounding():
    ep = Endpoint("temperature", value_type="float", format="")
    ep.set(3.14159)
    ep.update_state()
    assert ep.to_text() == "3.14159"


def test_format_applies_before_unit_is_appended():
    ep = Endpoint("temperature", value_type="float", unit="°C")
    ep.set(23.449)
    ep.update_state()
    assert ep.to_text() == "23.4 °C"


def test_formatted_text_round_trips_through_from_text():
    ep = Endpoint("temperature", value_type="float", unit="°C")
    ep.set(23.449)
    ep.update_state()
    assert ep.from_text(ep.to_text()) == 23.4


def test_explicit_int_format_applies():
    ep = Endpoint("count", value_type="int", format="04d")
    ep.set(7)
    ep.update_state()
    assert ep.to_text() == "0007"


# ---------- datetime ----------

def test_datetime_format_defaults_to_full_timestamp():
    ep = Endpoint("sunrise", value_type="datetime")
    assert ep.format == "%Y-%m-%d %H:%M:%S"


def test_datetime_to_text_formats_as_local_time():
    import datetime as dt
    ts = dt.datetime(2026, 10, 14, 6, 42, 50).timestamp()
    ep = Endpoint("sunrise", value_type="datetime", format="%H:%M:%S")
    ep.set(ts)
    ep.update_state()
    assert ep.to_text() == "06:42:50"


def test_datetime_round_trips_through_from_text():
    import datetime as dt
    ts = dt.datetime(2026, 10, 14, 6, 42, 50).timestamp()
    ep = Endpoint("sunrise", value_type="datetime")
    ep.set(ts)
    ep.update_state()
    assert ep.from_text(ep.to_text()) == ts


def test_bool_to_text_and_from_text():
    ep = Endpoint("flag", value_type="bool")
    ep.set(True)
    ep.update_state()
    assert ep.to_text() == "true"
    assert ep.from_text("true") is True
    assert ep.from_text("false") is False


def test_bool_endpoint_coerces_raw_readings_to_bool():
    """Hardware and web APIs report 0/1, not native booleans.

    Without coercion `type: bool` would be metadata only -- get() would
    hand a script an int, so `is True` would fail. None (a failed read)
    must still survive as None rather than becoming False."""
    ep = Endpoint("is_day", value_type="bool")
    for raw, expected in ((0, False), (1, True), (255, True)):
        ep.set_raw(raw)
        ep.update_state()
        assert ep.get() is expected

    ep.set_raw(None)
    ep.update_state()
    assert ep.get() is None


def test_bool_coercion_runs_after_read_transform():
    """An inverting transform yields an int; it must still land as a bool."""
    ep = Endpoint("motion", value_type="bool", read_transform="1 - value")
    ep.set_raw(1)
    ep.update_state()
    assert ep.get() is False

    ep.set_raw(0)
    ep.update_state()
    assert ep.get() is True


def test_non_bool_endpoints_keep_their_raw_reading():
    """Coercion is scoped to bool -- nothing else changes shape."""
    ep = Endpoint("count", value_type="int")
    ep.set_raw(3)
    ep.update_state()
    assert ep.get() == 3

    untyped = Endpoint("mode")
    untyped.set_raw("auto")
    untyped.update_state()
    assert untyped.get() == "auto"


def test_values_mapping_to_text_uses_label():
    ep = Endpoint("state", value_type="int", values={0: "off", 1: "on"})
    ep.set(1)
    ep.update_state()
    assert ep.to_text() == "on"


def test_values_mapping_from_text_accepts_label_or_raw():
    ep = Endpoint("state", value_type="int", values={0: "off", 1: "on"})
    assert ep.from_text("on") == 1
    assert ep.from_text("On") == 1
    assert ep.from_text(1) == 1
    assert ep.from_text(0) == 0


def test_to_text_accepts_explicit_value_argument():
    ep = Endpoint("state", value_type="int", values={0: "off", 1: "on"})
    assert ep.to_text(0) == "off"


# ---------- sticky log values ----------

def _commit(ep, value):
    ep.set(value)
    ep.update_state()


def test_aggregation_defaults_to_max():
    ep = Endpoint("state")
    assert ep.aggregation == "max"


def test_invalid_aggregation_raises():
    with pytest.raises(ValueError):
        Endpoint("state", aggregation="bogus")


def test_get_sticky_value_none_before_subscribing():
    ep = Endpoint("state")
    assert ep.get_sticky_value("logger") is None


def test_update_sticky_value_noop_without_subscribers():
    ep = Endpoint("state")
    _commit(ep, 5)
    ep.update_sticky_value()  # must not raise
    assert ep.get_sticky_value("logger") is None


def test_update_sticky_value_noop_while_state_is_none():
    ep = Endpoint("state")
    ep.subscribe_sticky("logger")
    ep.update_sticky_value()
    assert ep.get_sticky_value("logger") is None


def test_update_sticky_value_tracks_running_max_by_default():
    ep = Endpoint("state", value_type="int")
    ep.subscribe_sticky("logger")
    _commit(ep, 3)
    ep.update_sticky_value()
    _commit(ep, 7)
    ep.update_sticky_value()
    _commit(ep, 2)
    ep.update_sticky_value()
    assert ep.get_sticky_value("logger") == 7


def test_update_sticky_value_tracks_running_min_when_configured():
    ep = Endpoint("state", value_type="int", aggregation="min")
    ep.subscribe_sticky("logger")
    _commit(ep, 3)
    ep.update_sticky_value()
    _commit(ep, 7)
    ep.update_sticky_value()
    _commit(ep, 2)
    ep.update_sticky_value()
    assert ep.get_sticky_value("logger") == 2


def test_invalidate_sticky_value_resets_to_none_and_starts_fresh_window():
    ep = Endpoint("state", value_type="int")
    ep.subscribe_sticky("logger")
    _commit(ep, 5)
    ep.update_sticky_value()
    ep.invalidate_sticky_value("logger")
    assert ep.get_sticky_value("logger") is None

    _commit(ep, 1)
    ep.update_sticky_value()
    assert ep.get_sticky_value("logger") == 1


def test_multiple_subscribers_track_independent_sticky_values():
    ep = Endpoint("state", value_type="int")
    ep.subscribe_sticky("fast_logger")
    ep.subscribe_sticky("slow_logger")

    _commit(ep, 3)
    ep.update_sticky_value()
    ep.invalidate_sticky_value("fast_logger")  # fast_logger samples every tick

    _commit(ep, 9)
    ep.update_sticky_value()
    ep.invalidate_sticky_value("fast_logger")

    # fast_logger only ever saw one value at a time since each invalidation
    assert ep.get_sticky_value("fast_logger") is None
    # slow_logger accumulated the running max across both ticks, untouched
    # by fast_logger's invalidations
    assert ep.get_sticky_value("slow_logger") == 9


def test_subscribe_sticky_is_idempotent_and_does_not_reset_sticky_value():
    ep = Endpoint("state", value_type="int")
    ep.subscribe_sticky("logger")
    _commit(ep, 5)
    ep.update_sticky_value()
    ep.subscribe_sticky("logger")
    assert ep.get_sticky_value("logger") == 5


def test_name_defaults_to_empty_string():
    ep = Endpoint("state")
    assert ep.name == ""


def test_name_is_distinct_from_description():
    ep = Endpoint("state", name="Corridor Light", description="A relay-driven switch")
    assert ep.name == "Corridor Light"
    assert ep.description == "A relay-driven switch"


# ---------- read_transform / write_transform ----------

def test_read_write_transform_default_to_none_and_are_identity():
    ep = Endpoint("state", value_type="float")
    ep.set_raw(23.4)
    ep.update_state()
    assert ep.get() == 23.4
    assert ep.to_raw(23.4) == 23.4


def test_read_transform_applies_calibration_offset_on_set_raw():
    ep = Endpoint("temp", value_type="float", read_transform="value - 1.5")
    ep.set_raw(20.0)
    ep.update_state()
    assert ep.get() == 18.5


def test_read_transform_skipped_for_none_raw_value():
    ep = Endpoint("temp", value_type="float", read_transform="value - 1.5")
    ep.set_raw(None)
    ep.update_state()
    assert ep.get() is None


def test_read_transform_inverts_binary_polarity():
    ep = Endpoint("motion", value_type="int", read_transform="1 - value")
    ep.set_raw(0)
    ep.update_state()
    assert ep.get() == 1
    ep.set_raw(1)
    ep.update_state()
    assert ep.get() == 0


def test_write_transform_applies_to_raw_value():
    ep = Endpoint("temp", value_type="float", writable=True, write_transform="value + 1.5")
    assert ep.to_raw(18.5) == 20.0


def test_write_transform_skipped_for_none_value():
    ep = Endpoint("temp", value_type="float", writable=True, write_transform="value + 1.5")
    assert ep.to_raw(None) is None


def test_plain_set_does_not_apply_read_transform():
    ep = Endpoint("temp", value_type="float", read_transform="value - 1.5")
    ep.set(20.0)
    ep.update_state()
    assert ep.get() == 20.0


def test_invalid_read_transform_raises_value_error():
    with pytest.raises(ValueError):
        Endpoint("state", read_transform="__import__('os')")


def test_invalid_write_transform_raises_value_error():
    with pytest.raises(ValueError):
        Endpoint("state", write_transform="value +")


# ---------- value history ----------

def test_history_disabled_by_default():
    ep = Endpoint("temp", value_type="float")
    assert ep.history_size == 0
    assert ep.get_history() == []
    _commit(ep, 5.0)
    assert ep.record_history() is False
    assert ep.get_history() == []


def test_history_records_committed_state_oldest_first():
    ep = Endpoint("temp", value_type="float", history=4)
    for value in (1.0, 2.0, 3.0):
        _commit(ep, value)
        assert ep.record_history() is True
    assert ep.get_history() == [1.0, 2.0, 3.0]


def test_history_is_bounded_and_drops_oldest():
    ep = Endpoint("temp", value_type="float", history=3)
    for value in (1.0, 2.0, 3.0, 4.0, 5.0):
        _commit(ep, value)
        ep.record_history()
    assert ep.get_history() == [3.0, 4.0, 5.0]


def test_record_history_skips_none_and_reports_false():
    ep = Endpoint("temp", value_type="float", history=4)
    assert ep.get() is None
    assert ep.record_history() is False
    assert ep.get_history() == []


def test_record_history_skips_non_numeric_value():
    ep = Endpoint("state", history=4)
    _commit(ep, "warm")
    assert ep.record_history() is False
    assert ep.get_history() == []


def test_record_history_skips_nan():
    ep = Endpoint("temp", value_type="float", history=4)
    _commit(ep, float("nan"))
    assert ep.record_history() is False
    assert ep.get_history() == []


def test_record_history_accepts_bool_values():
    ep = Endpoint("motion", value_type="bool", history=4)
    _commit(ep, True)
    assert ep.record_history() is True
    assert ep.get_history() == [True]


def test_record_history_records_repeated_identical_values():
    # History samples current state on cadence, not on change -- a stalled
    # sensor's unchanged value is deliberately re-recorded each interval
    # (see record_history()'s docstring), unlike update_state()'s _event,
    # which only fires on an actual change.
    ep = Endpoint("temp", value_type="float", history=4)
    _commit(ep, 5.0)
    ep.record_history()
    ep.record_history()
    assert ep.get_history() == [5.0, 5.0]


def test_invalid_history_size_raises():
    with pytest.raises(ValueError):
        Endpoint("temp", history=-1)
    with pytest.raises(ValueError):
        Endpoint("temp", history=True)
    with pytest.raises(ValueError):
        Endpoint("temp", history=4.5)


def test_history_interval_without_history_raises():
    with pytest.raises(ValueError):
        Endpoint("temp", history_interval=300.0)


def test_history_size_zero_with_interval_raises():
    with pytest.raises(ValueError):
        Endpoint("temp", history=0, history_interval=300.0)


def test_history_interval_defaults_to_none():
    ep = Endpoint("temp", value_type="float", history=4)
    assert ep.history_interval is None


def test_history_interval_stored_when_declared():
    ep = Endpoint("temp", value_type="float", history=4, history_interval=300.0)
    assert ep.history_interval == 300.0


def test_history_and_sticky_track_independently():
    ep = Endpoint("temp", value_type="float", history=4)
    ep.subscribe_sticky("logger")
    _commit(ep, 3.0)
    ep.update_sticky_value()
    ep.record_history()
    _commit(ep, 7.0)
    ep.update_sticky_value()
    ep.record_history()
    assert ep.get_sticky_value("logger") == 7.0
    assert ep.get_history() == [3.0, 7.0]


# ---------- min/max as the valid range of readings ----------

def _ranged(**kwargs):
    return Endpoint("temp", value_type="float", min=-10, max=50, **kwargs)


def test_set_raw_drops_a_reading_outside_the_range():
    ep = _ranged()
    for raw in (85.0, -40.0):
        ep.set_raw(raw)
        ep.update_state()
        assert ep.get() is None
        assert ep.rejected_reading == raw


def test_set_raw_keeps_in_range_readings_and_clears_the_streak():
    ep = _ranged()
    ep.set_raw(85.0)
    ep.set_raw(20.0)
    ep.update_state()
    assert ep.get() == 20.0
    assert ep.rejected_reading is None
    ep.set_raw(-10)
    ep.set_raw(50)
    ep.update_state()
    assert ep.get() == 50


def test_a_dropped_reading_does_not_count_as_a_fresh_read():
    ep = _ranged()
    ep.set_raw(85.0)
    assert ep.get_last_read_time() is None
    ep.set_raw(20.0)
    assert ep.get_last_read_time() is not None


def test_a_failed_fetch_keeps_the_rejection_streak():
    ep = _ranged()
    ep.set_raw(85.0)
    ep.set_raw(None)
    assert ep.rejected_reading == 85.0


def test_read_transform_runs_before_the_range_check():
    ep = Endpoint("temp", value_type="float", min=0, max=40, read_transform="value + 10")
    ep.set_raw(35.0)
    ep.update_state()
    assert ep.get() is None
    ep.set_raw(25.0)
    ep.update_state()
    assert ep.get() == 35.0


def test_a_one_sided_range_only_checks_that_side_on_reads():
    ep = Endpoint("level", value_type="int", min=0)
    ep.set_raw(10_000)
    ep.update_state()
    assert ep.get() == 10_000
    ep.set_raw(-1)
    ep.update_state()
    assert ep.get() is None


def test_bool_and_text_readings_are_not_range_checked():
    flag = Endpoint("on", value_type="bool", min=10, max=20)
    flag.set_raw(1)
    flag.update_state()
    assert flag.get() is True
    text = Endpoint("mode", value_type="str", min=0, max=1)
    text.set_raw("auto")
    text.update_state()
    assert text.get() == "auto"


def test_fetch_logs_once_per_out_of_range_streak(caplog):
    import asyncio
    import logging

    from phc.devices.virtual.device import VirtualDevice

    device = VirtualDevice("probe", endpoints=[_ranged()])
    # Attached directly: propagation depends on earlier tests' load_system().
    logger = logging.getLogger("phc.health")
    previous = logger.propagate, logger.level
    logger.addHandler(caplog.handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        for value in (85.0, 90.0, 20.0):
            device.transmit({"temp": value})
            asyncio.run(device.fetch())
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate, logger.level = previous
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "reading 85.0 outside valid range -10..50, ignored" in messages[0]
    assert "back in valid range" in messages[1]
