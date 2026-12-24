"""Simulator state checks. Run from backend/: python -m pytest -q"""

from sim import World


def test_rollback_after_two_bad_deploys_restores_the_last_good_release():
    w = World()
    w.inject("payments", "bad_deploy", now=1.0)
    events = w.inject("payments", "bad_deploy", now=2.0)
    assert w.services["payments"].version == "v2.3.2"
    # the second deploy is still rolled back to the release before the fault
    assert events[0]["labels"]["previous"] == "v2.3.0"

    fixed, _ = w.remediate("payments", "rollback", now=3.0)
    assert fixed
    assert w.services["payments"].version == "v2.3.0"


def test_bad_deploy_after_another_fault_records_the_running_release():
    w = World()
    w.inject("payments", "crash", now=1.0)
    w.inject("payments", "bad_deploy", now=2.0)
    s = w.services["payments"]
    assert (s.version, s.prev_version) == ("v2.3.1", "v2.3.0")
