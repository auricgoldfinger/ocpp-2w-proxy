"""The Bruno collection has one valid request per charger-bound OCPP action."""

import json
import re
from pathlib import Path

import pytest

from ocpp_2w_proxy import CHARGER_BOUND_ACTIONS

COMMANDS_DIR = Path(__file__).resolve().parent.parent / "bruno" / "commands"
BODY_BLOCK = re.compile(r"^body:json \{\n(.*?)\n\}$", re.MULTILINE | re.DOTALL)


def _body(path: Path) -> dict:
    match = BODY_BLOCK.search(path.read_text())
    assert match, f"{path.name} has no body:json block"
    return json.loads(match.group(1).replace("{{timeout}}", "30"))


def test_requests_cover_exactly_the_charger_bound_actions() -> None:
    assert {path.stem.split("-")[0] for path in COMMANDS_DIR.glob("*.bru")} == set(CHARGER_BOUND_ACTIONS)


@pytest.mark.parametrize(
    "path",
    sorted(COMMANDS_DIR.glob("*.bru")),
    ids=lambda p: p.stem,
)
def test_body_is_valid_json_matching_filename(path: Path) -> None:
    body = _body(path)
    assert body["action"] == path.stem.split("-")[0]
    assert isinstance(body["payload"], dict)
    assert body["timeout"] == 30


BRUNO_DIR = COMMANDS_DIR.parent
MONITOR_REQUESTS = sorted((BRUNO_DIR / "monitor").glob("*.bru"))
GET_URL = re.compile(r"^get \{\n\s+url: (\S+)$", re.MULTILINE)


def test_there_are_monitor_requests() -> None:
    assert MONITOR_REQUESTS


@pytest.mark.parametrize("path", MONITOR_REQUESTS, ids=lambda p: p.stem)
def test_monitor_request_gets_charge_sessions(path: Path) -> None:
    match = GET_URL.search(path.read_text())
    assert match, f"{path.name} has no get block"
    assert match[1].startswith("{{monitorUrl}}/api/charge-sessions")


@pytest.mark.parametrize("environment", sorted((BRUNO_DIR / "environments").glob("*.bru")), ids=lambda p: p.stem)
def test_environment_defines_monitor_url(environment: Path) -> None:
    assert re.search(r"^\s+monitorUrl: http\S+$", environment.read_text(), re.MULTILINE)
