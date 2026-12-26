"""Phraseology config: templates load, render, and cover every brain key."""

import json
from pathlib import Path

import pytest

from brain import Phraseology

PHRASEOLOGY = Path(__file__).resolve().parent.parent / "phraseology.json"

# Every template key the brain can render. Keep in sync with brain.py.
REQUIRED_TEMPLATES = {
    "trainer_echo_on",
    "trainer_echo_off",
    "trainer_unknown",
    "authentication_not_implemented",
    "runway_check", "wrong_agency", "capability_on_stingray", "stingray_picture", "stingray_picture_clean",
    "stingray_no_picture", "stingray_bogey_dope", "stingray_declare",
    "stingray_declare_position", "stingray_steer", "stingray_steer_angels",
    "stingray_not_found", "stingray_mission_unavailable",
    "emergency_not_implemented",
    "taxi", "hold_short", "takeoff", "line_up", "lineup_readback",
    "lineup_readback_straight",
    "hold_short_traffic", "continue_approach",
    "ground_ack", "ground_info", "ground_info_readback", "readback_correct",
    "readback_reminder",
    "tower_ack", "control_handoff_repeat",
    "inbound_outside", "inbound_inside", "inbound_via_gate",
    "report_runway_in_sight", "cleared_land", "cleared_overhead", "break_ack",
    "departure_exit", "contact_tower", "contact_control", "control_join",
    "control_join_straight",
    "control_join_nohdg", "control_join_requested",
    "control_join_requested_straight",
    "control_join_requested_nohdg",
    "contact_ground", "taxi_parking", "control_contact",
    "control_climb", "control_descend", "control_descend_step", "control_too_early",
    "contact_stingray", "contact_agency", "agency_ack",
    "stingray_ack", "stingray_radar_contact", "stingray_radar_contact_altitude",
    "stingray_rtb_copy",
    "stingray_contact_control", "stingray_bullseye_challenge",
    "stingray_bullseye_fallback", "stingray_training_not_ready",
    "stingray_training_task", "stingray_training_active",
    "stingray_training_complete", "stingray_training_altitude",
    "stingray_training_cancelled", "stingray_training_no_active",
    "contact_tower_from_control",
    "go_around", "go_around_continue_circuit", "ctr_warning", "roger", "wind_check",
    "say_again",
    "say_again_no_callsign",
    "radio_check", "atc_online",
    "state_reset", "state_reset_ground", "cancel_ack", "cancel_clarify",
    "help_idle", "help_clearance", "help_taxi", "help_holding", "help_lineup",
    "help_departure", "help_airborne", "help_airborne_on_control",
    "help_stingray", "help_stingray_nobullseye",
    "help_inbound", "help_landing",
    "help_escape",
    "position_challenge", "directions_gate", "directions_field",
    "directions_unknown", "vectors", "speed_restriction_ctr",
    "speed_restriction_none", "stingray_tanker_approved",
    "speed_position_unknown",
}


def test_phraseology_is_valid_json():
    data = json.loads(PHRASEOLOGY.read_text(encoding="utf-8"))
    assert "templates" in data
    assert "variables" in data


def test_all_required_templates_present():
    data = json.loads(PHRASEOLOGY.read_text(encoding="utf-8"))
    missing = REQUIRED_TEMPLATES - set(data["templates"])
    assert not missing, f"missing templates: {missing}"


def test_render_fills_placeholders():
    ph = Phraseology.load()
    text = ph.render("taxi", callsign="Colt 1", tower="Kutaisi Tower",
                     ground="Kutaisi Ground", runway="25", wind="calm")
    assert "Colt 1" in text
    assert "{" not in text  # no unfilled placeholders


def test_render_unknown_key_raises():
    ph = Phraseology.load()
    with pytest.raises(KeyError):
        ph.render("does_not_exist", callsign="Colt 1")


def test_every_template_renders_with_common_fields():
    """Every template must render given the fields the brain always supplies."""
    ph = Phraseology.load()
    common = dict(control_full="Kutaisi Control", callsign="Colt 1", tower="Kutaisi Tower",
                  ground="Kutaisi Ground", control="Kutaisi Control",
                  runway="25", wind="calm", squawk="4201", taxi_route="Sierra Echo",
                  downwind="left", channel="8", tower_channel="7",
                  ground_channel="6", heading="150", turn="right",
                  turnout="right", altitude="1500 ft", angels="15", qnh="2992",
                  descent_altitude="1500 feet",
                  gate="East", position="4 miles north",
                  agency="Kutaisi Tower", bearing="090", distance="12",
                  airfield="Kutaisi", vector_runway="25", parking="Ramp South",
                  holding="Holding C", stingray="Stingray", range="40",
                  direction="above",
                  target="Control", target_channel="8", bullseye="bullseye 065 for 40",
                  point="bullseye", actual_angels="15", capability="PICTURE",
                  answer="hostile", aspect="hot", size="single",
                  count="1 group", mission="CAP",
                  groups="Bulls 065 for 40, Angels 20, single.")
    common["speed"] = "300"
    common["tanker"] = "Texaco 2 on channel 20"
    for key in REQUIRED_TEMPLATES:
        text = ph.render(key, **common)
        assert "{" not in text, f"{key} left a placeholder unfilled"
