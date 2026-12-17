import pytest

from ocpp_2w_proxy.monitor.headline import HEADLINES, headline
from ocpp_2w_proxy.monitor.meter_values import ENERGY, POWER, latest_reading, number, register_value


def meter(*sampled, more=()):
    return {"connectorId": 1, "meterValue": [*more, {"timestamp": "t", "sampledValue": list(sampled)}]}


@pytest.mark.parametrize(
    ("action", "payload", "expected"),
    [
        (
            "MeterValues",
            meter(
                {"value": " 7400 ", "measurand": "Power.Active.Import", "unit": "W"},
                {"value": "1234500", "unit": "Wh"},
            ),
            "7.4 kW · 1234.5 kWh",
        ),
        ("MeterValues", meter({"value": "1234.5", "unit": "kWh", "measurand": ENERGY}), "1234.5 kWh"),
        ("MeterValues", meter({"value": "7.4", "measurand": POWER, "unit": "kW"}), "7.4 kW"),
        ("MeterValues", meter({"value": "n/a"}), None),
        ("MeterValues", meter({"value": "5", "measurand": "Temperature", "unit": "Celsius"}), None),
        ("MeterValues", {"meterValue": "garbage"}, None),
        ("MeterValues", {"meterValue": [None, {"sampledValue": None}]}, None),
        ("MeterValues", {}, None),
        ("StatusNotification", {"connectorId": 1, "status": "Charging", "errorCode": "NoError"}, "Charging"),
        ("StatusNotification", {"status": "Faulted", "errorCode": "GroundFailure"}, "Faulted · GroundFailure"),
        ("StatusNotification", {"status": 3}, None),
        ("StartTransaction", {"connectorId": 1, "idTag": "***4F2A", "meterStart": 1234500}, "1234.5 kWh"),
        ("StartTransaction", {"meterStart": "x"}, None),
        ("StopTransaction", {"meterStop": 1241921, "reason": "EVDisconnected"}, "1241.9 kWh · EVDisconnected"),
        ("StopTransaction", {"meterStop": " 10 "}, "0.0 kWh"),
        ("StopTransaction", {"reason": "Local"}, "Local"),
        ("Authorize", {"idTag": "***4F2A"}, "***4F2A"),
        ("Authorize", {}, None),
        (
            "BootNotification",
            {"chargePointVendor": "KEBA", "chargePointModel": "P30", "firmwareVersion": "3.10"},
            "KEBA P30 · 3.10",
        ),
        ("BootNotification", {"chargePointModel": "P30"}, "P30"),
        ("BootNotification", {}, None),
        ("Heartbeat", {}, None),
        ("Heartbeat", {"currentTime": "2026-10-15T12:00:00Z"}, "2026-10-15T12:00:00Z"),
        ("Reset", {"type": "Soft"}, None),
        (None, {}, None),
    ],
)
def test_headline(action, payload, expected):
    assert headline(action, payload) == expected


@pytest.mark.parametrize("action", sorted(HEADLINES))
@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "x",
        {"meterValue": [{"sampledValue": [None, 3]}]},
        {"meterValue": [{"sampledValue": [{"value": "10", "location": ["Outlet"]}]}]},
        {"meterValue": [{"sampledValue": [{"value": "10", "unit": {"Wh": 1}}]}]},
        {"meterStart": float("nan"), "meterStop": float("inf")},
    ],
)
def test_headline_never_raises_on_malformed_payloads(action, payload):
    headline(action, payload)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" 1.2", 1.2),
        (3, 3.0),
        (2.5, 2.5),
        ("", None),
        ("abc", None),
        (True, None),
        (None, None),
        ("nan", None),
        (" inf", None),
        ("-Infinity", None),
        ("1e400", None),
        (float("nan"), None),
        (float("inf"), None),
        (10**400, None),
    ],
)
def test_number(value, expected):
    assert number(value) == expected


def test_latest_reading_prefers_the_newest_meter_value_and_the_phase_total():
    payload = meter(
        {"value": "230", "measurand": POWER, "phase": "L1"},
        {"value": "690", "measurand": POWER},
        more=[{"sampledValue": [{"value": "1", "measurand": POWER}]}],
    )
    assert latest_reading(payload, POWER) == 690.0


def test_latest_reading_sums_the_phases_when_no_total_exists():
    payload = meter(*({"value": value, "measurand": POWER, "phase": phase} for phase, value in PHASES_230))
    assert latest_reading(payload, POWER) == 690.0


PHASES_230 = (("L1", "230"), ("L2", "231"), ("L3", "229"))


def sample(value, **fields):
    return {"value": str(value), "measurand": POWER, **fields}


@pytest.mark.parametrize(
    ("sampled", "measurand", "expected"),
    [
        pytest.param([sample(v, phase=p) for p, v in PHASES_230], POWER, 690.0, id="power on 3 phases"),
        pytest.param(
            [{"value": "1.5", "unit": "kWh", "phase": p} for p in ("L1", "L2", "L3")],
            ENERGY,
            4500.0,
            id="kWh on 3 phases",
        ),
        pytest.param(
            [sample(1000), *(sample(v, phase=p) for p, v in PHASES_230)], POWER, 1000.0, id="total beats phases"
        ),
        pytest.param([sample(100, phase="L1"), sample(200, phase="L2")], POWER, 300.0, id="only some phases"),
        pytest.param([sample(n, phase=f"L{n}-N") for n in (1, 2, 3)], POWER, 6.0, id="phase-to-neutral fallback"),
        pytest.param([sample(5, phase="L1"), sample(99, phase="N")], POWER, 5.0, id="neutral ignored"),
        pytest.param([sample(5, phase="L1-L2")], POWER, None, id="line-to-line ignored"),
        pytest.param([sample(7, location="EV")], POWER, 7.0, id="EV only"),
        pytest.param(
            [sample(7, location="Cable"), sample(8, location="EV")], POWER, 7.0, id="other locations in order"
        ),
        pytest.param([sample(7, location="EV"), sample(6, location="Inlet")], POWER, 6.0, id="inlet beats other"),
        pytest.param(
            [sample(5, unit="furlong"), sample(7, location="Inlet")], POWER, 7.0, id="unusable outlet falls to inlet"
        ),
        pytest.param([sample(7, location="Inlet")], POWER, 7.0, id="inlet without outlet"),
        pytest.param([sample(7, location="Inlet"), sample(9, location="Outlet")], POWER, 9.0, id="outlet beats inlet"),
        pytest.param([sample(8), sample(7, location="Inlet")], POWER, 8.0, id="missing location is outlet"),
        pytest.param([sample(5, format="SignedData"), sample(3, format="Raw")], POWER, 3.0, id="signed skipped"),
        pytest.param([sample(5, unit="furlong")], POWER, None, id="unknown unit skipped"),
        pytest.param([sample(0), sample(4, phase="L1")], POWER, 0.0, id="zero total is still a total"),
        pytest.param("x", POWER, None, id="not a list"),
        pytest.param([sample(5, location=["Outlet"]), sample(7, location="Inlet")], POWER, 7.0, id="list location"),
        pytest.param([sample(5, location={"x": 1})], POWER, None, id="object location"),
        pytest.param([sample(5, unit=["W"]), sample(7, location="Inlet")], POWER, 7.0, id="list unit"),
        pytest.param([sample("nan"), sample(7, location="Inlet")], POWER, 7.0, id="NaN value"),
    ],
)
def test_register_value(sampled, measurand, expected):
    assert register_value(sampled, measurand) == expected
