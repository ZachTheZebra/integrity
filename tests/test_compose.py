import pathlib


def test_compose_sets_retention_and_skips_the_coordinator():
    text = pathlib.Path("compose.yaml").read_text()
    assert "VELOCITY_HOLD_GRACE=7d" in text
    assert "VELOCITY_SNAPSHOT_RETENTION=7d" in text
    assert "coordinator" not in text.lower()
    assert "etcd" not in text.lower()
    assert "osprey" in text.lower()
    assert "coop" in text.lower()
