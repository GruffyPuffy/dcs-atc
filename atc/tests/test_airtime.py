"""Everybody takes turns on the radio (`airtime.py`)."""

import pytest

import suite
from airtime import THINKING_S, Call, on_the_air
from srs_client import SrsClient


def heard(*calls):
    return [(round(c.started), c.text.split()[0]) for c in on_the_air(calls)]


def words(first, count):
    return " ".join([first] + ["word"] * (count - 1))


def test_atc_waits_until_the_pilot_has_spoken():
    assert heard(Call(0, "tower", words("pilot", 27), pilot="Colt 1-1"),
                 Call(3, "tower", "atc")) == [(0, "pilot"), (10, "atc")]


def test_an_answer_comes_after_the_question():
    question = Call(0, "tower", words("ask", 27), pilot="Colt 1-1")
    answer = Call(0, "tower", "answer", answer=True)
    on_the_air([question, answer])
    assert answer.started == pytest.approx(10 + THINKING_S, abs=0.3)


def test_channels_do_not_wait_for_each_other():
    assert heard(Call(0, "tower", words("pilot", 27), pilot="Colt 1-1"),
                 Call(1, "ground", "atc")) == [(0, "pilot"), (1, "atc")]


def test_a_warning_goes_first_and_ignores_the_quiet_gap():
    calls = [Call(0, "tower", words("one", 27), gap=5),
             Call(1, "tower", "two", gap=5),
             Call(2, "tower", "warning", emergency=True)]
    assert heard(*calls)[1:] == [(10, "warning"), (10, "two")] or (
        heard(*calls)[1][1] == "warning")


def test_go_around_cancels_a_landing_clearance_that_still_waits():
    calls = [Call(0, "tower", words("busy", 27), to="Uzi 3-1"),
             Call(1, "tower", "Ford 2-1, cleared to land", to="Ford 2-1"),
             Call(1, "tower", "Colt 1-1, cleared to land", to="Colt 1-1"),
             Call(2, "tower", "Ford 2-1, go around", to="Ford 2-1",
                  emergency=True),
             Call(3, "tower", "Ford 2-1, cleared to land", to="Ford 2-1"),
             Call(90, "tower", "Ford 2-1, cleared to land", to="Ford 2-1")]
    assert [c.text for c in on_the_air(calls)[1:]] == [
        "Ford 2-1, go around", "Colt 1-1, cleared to land",
        "Ford 2-1, cleared to land"]
    assert calls[-1].started >= 90


class Sim:
    _started = 0.0


@pytest.mark.parametrize("to,broken", [("Ford 2-1", 1), ("Colt 1-1", 0)])
def test_the_suite_sees_a_clearance_after_the_go_around(
        monkeypatch, to, broken):
    monkeypatch.setattr(SrsClient, "_overtaken", lambda *a: False)
    rules = suite.Rules(Sim())
    rules.calls = [
        Call(0, "tower", words("busy", 27), to="Uzi 3-1"),
        Call(1, "tower", "runway 25, cleared to land", to="Ford 2-1"),
        Call(2, "tower", "go around", to=to, emergency=True)]
    rules._airtime()
    late = [line for line in rules.broken if "after" in line]
    assert len(late) == broken


def test_the_suite_sees_a_warning_that_is_late():
    rules = suite.Rules(Sim())
    rules.calls = [Call(0, "tower", words("talks", 60), pilot="Uzi 3-1"),
                   Call(1, "tower", "go around", to="Ford 2-1",
                        emergency=True)]
    rules._airtime()
    assert "late on the air" in rules.broken[0]
