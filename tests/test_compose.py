import pathlib


def test_compose_sets_retention_and_skips_the_coordinator():
    text = pathlib.Path("compose.yaml").read_text()
    assert "VELOCITY_HOLD_GRACE=7d" in text
    assert "VELOCITY_SNAPSHOT_RETENTION=7d" in text
    assert "coordinator" not in text.lower()
    assert "etcd" not in text.lower()
    assert "osprey" in text.lower()
    assert "coop" in text.lower()


def test_velocity_plugin_is_a_pinned_commit():
    text = pathlib.Path("compose.yaml").read_text()
    readme = pathlib.Path("README.md").read_text()
    sha = "5c2159bcf47afc018c0f526d0a9fceaf627ae2e0"
    assert sha in text
    assert sha in readme
    assert "git clone" not in text
    assert "velocity.sml" not in text
