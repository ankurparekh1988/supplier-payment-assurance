from spa.domain.ids import new_epoch


def test_an_epoch_is_a_time_ordered_uuid_version_7() -> None:
    first, second = new_epoch(), new_epoch()
    assert first.version == 7
    assert first.variant == "specified in RFC 4122"
    # The leading 48 bits are milliseconds since the epoch: later ids never sort earlier.
    assert first.int >> 80 <= second.int >> 80
    assert first != second
