"""Fixtures for Pawport tests.

Tests drive the real client against ``FakePawport``, an in-memory stand-in
for the cloud API mounted on Home Assistant's aiohttp mocker, so the whole
path from entity to HTTP request is exercised.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
import re
from typing import Any

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.pawport.api import API_URL, GRAPHQL_URL
from custom_components.pawport.const import CONF_AUTH_TOKEN, CONF_REFRESH_TOKEN, DOMAIN

EMAIL = "pet-owner@example.com"
PASSWORD = "hunter2"
TOKEN = "11111111-2222-3333-4444-555555555555"
NEW_TOKEN = "66666666-7777-8888-9999-000000000000"
CODE = "123456"
USER_ID = "4242"
DOOR_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

DOOR_STATE: dict[str, Any] = {
    "doorID": DOOR_ID,
    "behavior": None,  # stays null even while the door is held open
    "doorActivityIndicator": 20,  # CLOSED_BUTTON
    "powerState": 1,
    "batteryChargeLevel": 87,
    "doorLocked": 1,
    "firmwareVersion": "2.4.1",
    "latestAvailableFirmwareVersion": "2.4.1",
    "isFirmwareUpdateAvailable": False,
    # Plugged in with a battery fitted, not charging.
    "chargerDetails": 1,
    "offlineSince": None,
    "updatedAt": "2026-10-06T20:00:00.000Z",
    "openTime": 10,
    "leftAngle": 90,
    "speakerVolume": 3,
    "soundEnabled": True,
    "ledEnabled": True,
    "ledBrightness": 132,  # level 4 with the door's +128 flag
    "ledColor": {"red": 94, "green": 225, "blue": 90},
    "insideRange": 2,
    "outsideRange": 3,
    "controlPanelLockout": False,
    "rainLockEnabled": True,
    "lightningLockEnabled": False,
    "rainLockActive": False,
    "lightningLockActive": False,
    # Firmware 3.x, read by the separate doorHealth query.
    "bootGeneration": "16973971381026981907",
    "lastHeartbeatAt": None,  # set to "now" by user_context()
}

# doors[].cloudProtocol (a JSON scalar) for the doorHealth query, trimmed
# from a live firmware 3.0.52 door.
HEALTH_REPORT: dict[str, Any] = {
    "updated_at": "2026-12-16 04:48:35",
    "power_observed_monotonic_ms": "8955398",
    "boot_generation": "16973971381026981907",
    "door_health": "healthy",
    "power_health": "healthy",
    "access_health": "healthy",
    "ui_health": "healthy",
    "fault_health": "healthy",
    "active_fault_mask": "0",
    "latch_phase": "locked",
    "authorized_identity_count": 2,
    "motion_admission": {"motor_admitted_open": True, "rejection_reason": 0},
}

ROAM_SCHEDULE_ID = "roam-1"
ROAM_SCHEDULE: dict[str, Any] = {
    "openScheduleID": ROAM_SCHEDULE_ID,
    "name": "Daytime",
    "isEnabled": False,
    "startTime": "09:00",
    "endTime": "17:00",
    "days": {"Mon": True, "Tue": True, "Wed": True, "Thu": True, "Fri": True},
}

# tagSleepHistory for the tag: two rests, one with no start (the cloud sends
# such entries after a tag resets).
SLEEP_HISTORY: dict[str, Any] = {
    "sleepModeSupport": "SUPPORTED",
    "sleepModeEnabled": True,
    "sleepHistory": {
        "intervals": [
            {"startAt": "2026-10-06T17:44:09.782Z", "endAt": "2026-10-06T17:44:40.782Z"},
            {"startAt": "2026-10-06T17:21:24.782Z", "endAt": "2026-10-06T17:22:25.782Z"},
            {"startAt": None, "endAt": None},
        ]
    },
}
MATTER_CODE = "MT:TEST-NOT-A-REAL-CODE"

# The real door lists its inside and outside sensor modules.
SENSORS: list[dict[str, Any]] = [
    {"sensorType": 1, "isConnected": True, "firmwareVersion": "2.2.7"},
    {"sensorType": 2, "isConnected": False, "firmwareVersion": "2.2.7"},
]

PET_ID = "pet-1"
HOME_TIMEZONE = "America/Los_Angeles"
TAG_ID = "tag-1"
ACTIVITY_DAY = "2026-10-06 00:00:00"  # as the cloud sends it

PET: dict[str, Any] = {
    "petID": PET_ID,
    "name": "Biscuit",
    "species": {"name": "Dog"},
    "latestActivity": {
        "date": ACTIVITY_DAY,
        "timeOutsideTotal": 1800,
        "tripsOutside": 1,
        "activity": {
            "transits": [
                # Out at 10:00, back in at 10:30 (location is where the pet
                # opened the door from: 1 inside, 2 outside). Like the real
                # cloud, the times are the home's local time with no offset.
                {"doorID": DOOR_ID, "transitAt": "2026-10-06 10:30:00", "location": 2},
                {"doorID": DOOR_ID, "transitAt": "2026-10-06 10:00:00", "location": 1},
            ]
        },
    },
}

TAG: dict[str, Any] = {
    "tagID": TAG_ID,
    "name": "Biscuit's tag",
    "petID": PET_ID,
    "batteryLevel": 2.96,  # volts, 80% on the app's 2.0-3.2 V scale
    "isOnline": True,
    # Read by the separate tagFirmware query.
    "firmwareVersion": "3.0.19",
    "latestAvailableFirmwareVersion": "3.0.19",
}

SCHEDULE_ID = "sched-1"

LOCK_SCHEDULE: dict[str, Any] = {
    "doorLockScheduleID": SCHEDULE_ID,
    "doorID": DOOR_ID,
    "name": "Night",
    "isEnabled": True,
    "startTime": "21:00",
    "endTime": "06:00",
    "permission": "IN_ONLY",
    "days": {
        "Mon": True,
        "Tue": True,
        "Wed": True,
        "Thu": True,
        "Fri": True,
        "Sat": False,
        "Sun": False,
    },
}

LIGHT_SCHEDULE: dict[str, Any] = {
    "doorID": DOOR_ID,
    "isEnabled": False,
    "startTime": "19:00",
    "endTime": "07:00",
    "days": {
        "Mon": True,
        "Tue": True,
        "Wed": True,
        "Thu": True,
        "Fri": True,
        "Sat": True,
        "Sun": True,
    },
}

# sendDoorCommand command -> (argument, doorStates field) for plain settings.
SETTINGS: dict[str, tuple[str, str]] = {
    "set_sound_enabled": ("enable", "soundEnabled"),
    "set_leds_enabled": ("enable", "ledEnabled"),
    "set_control_panel_lockout": ("enable", "controlPanelLockout"),
    "set_rain_lock_enabled": ("enable", "rainLockEnabled"),
    "set_lightning_lock_enabled": ("enable", "lightningLockEnabled"),
    "set_volume": ("volume", "speakerVolume"),
    "set_brightness": ("ledBrightness", "ledBrightness"),
    "set_inside_range": ("range", "insideRange"),
    "set_outside_range": ("range", "outsideRange"),
    "set_open_time": ("durationSeconds", "openTime"),
    "set_left_angle": ("angle", "leftAngle"),
}


def user_context() -> dict[str, Any]:
    """Return a fresh ``userContext`` for one door."""
    return {
        "userID": USER_ID,
        "profile": {"emailAddress": EMAIL},
        "homes": [{"homeID": "home-1", "timezone": HOME_TIMEZONE}],
        "doors": [
            {
                "doorID": DOOR_ID,
                "name": "Dog Door",
                "homeID": "home-1",
                "sensors": copy.deepcopy(SENSORS),
                "openSchedules": [copy.deepcopy(ROAM_SCHEDULE)],
                "cloudProtocol": {
                    "version": 2,
                    "matterOnboardingPayload": MATTER_CODE,
                    "state": copy.deepcopy(HEALTH_REPORT),
                },
            }
        ],
        "doorStates": [
            {**copy.deepcopy(DOOR_STATE), "lastHeartbeatAt": datetime.now(UTC).isoformat()}
        ],
        "pets": [copy.deepcopy(PET)],
        "tags": [copy.deepcopy(TAG)],
        "doorLockSchedules": [copy.deepcopy(LOCK_SCHEDULE)],
        "doorLightSchedules": [copy.deepcopy(LIGHT_SCHEDULE)],
    }


class FakePawport:
    """In-memory Pawport cloud.

    Holds account state that door commands mutate, accepts exactly one
    valid token at a time, and lets a test override any endpoint's response.
    """

    def __init__(self) -> None:
        """Start with one locked door and TOKEN as the valid session."""
        self.context = user_context()
        self.valid_token = TOKEN
        self.issue_token = NEW_TOKEN
        self.code = CODE
        self.password = PASSWORD
        # Most accounts have no password: the app offers no way to set one.
        self.password_supported = False
        self.overrides: dict[str, AiohttpClientMockResponse | Exception] = {}
        self.commands: list[tuple[str, dict[str, Any]]] = []
        # When set, door commands are accepted but change nothing, like the
        # real cloud in the seconds before a change lands.
        self.lagging = False
        self.codes_sent: list[str] = []
        self.sleep: dict[str, dict[str, Any]] = {TAG_ID: copy.deepcopy(SLEEP_HISTORY)}
        # field -> GraphQL type: fields the cloud answers as unknown, the way
        # Apollo does when a field is renamed or removed.
        self.unknown_fields: dict[str, str] = {}
        self.mocker: AiohttpClientMocker | None = None

    def install(self, mocker: AiohttpClientMocker) -> None:
        """Mount the fake API on the aiohttp mocker."""
        self.mocker = mocker
        mocker.post(GRAPHQL_URL, side_effect=self._graphql)
        for path in ("/user", "/user/verify", "/user/password"):
            mocker.post(f"{API_URL}/api/public/auth{path}", side_effect=self._rest)

    def door_state(self) -> dict[str, Any]:
        """Return the mutable state of the one door."""
        state: dict[str, Any] = self.context["doorStates"][0]
        return state

    def _respond(self, method: str, url: Any, status: int, body: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(method, url, status=status, json=body)

    def _override(self, key: str, method: str, url: Any) -> AiohttpClientMockResponse | None:
        override = self.overrides.get(key)
        if isinstance(override, Exception):
            return AiohttpClientMockResponse(method, url, exc=override)
        return override

    async def _rest(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        path = url.path.removeprefix("/api/public/auth")
        if (override := self._override(path, method, url)) is not None:
            return override
        if path == "/user":
            self.codes_sent.append(data["emailAddress"])
            return self._respond(method, url, 200, {"passwordSupported": self.password_supported})
        if path == "/user/verify":
            if data["verificationCode"] != self.code:
                return self._respond(
                    method,
                    url,
                    422,
                    {
                        "message": "Validation error",
                        "errors": {"verificationCode": ["Verification code has expired"]},
                    },
                )
        elif data["password"] != self.password:
            return self._respond(
                method,
                url,
                422,
                {
                    "message": "Validation error",
                    "errors": {"credentials": ["Invalid email address or password"]},
                },
            )
        self.valid_token = self.issue_token
        return self._respond(method, url, 200, {"authToken": self.issue_token})

    async def _graphql(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        operation = data["operationName"]
        if (override := self._override(operation, method, url)) is not None:
            return override
        headers = self.mocker.mock_calls[-1][3] if self.mocker else {}
        if headers.get("x-auth-token") != self.valid_token:
            return self._respond(
                method,
                url,
                200,
                {
                    "errors": [
                        {"message": "Not authenticated", "extensions": {"code": "UNAUTHENTICATED"}}
                    ]
                },
            )
        for name, type_name in self.unknown_fields.items():
            if re.search(rf"(?<![\w$]){name}\b(?!\s*:)", data["query"]):
                message = f'Cannot query field "{name}" on type "{type_name}".'
                return self._respond(method, url, 400, {"errors": [{"message": message}]})
        if operation in ("authDataGet", "tagFirmware", "doorHealth"):
            return self._respond(method, url, 200, {"data": {"userContext": self.context}})
        variables = data["variables"]
        if operation == "mobileDoorLiveSnapshot":
            doors = [
                {"doorID": state["doorID"], "state": state} for state in self.context["doorStates"]
            ]
            return self._respond(method, url, 200, {"data": {operation: {"doors": doors}}})
        if operation == "tagSleepHistory":
            tag = self.sleep.get(variables["tagID"])
            body = {"tag": {"tagID": variables["tagID"], **tag} if tag is not None else None}
            return self._respond(method, url, 200, {"data": {"userContext": body}})
        if operation == "doorOpenScheduleEnabledSet":
            self.commands.append((operation, variables))
            for schedule in self.context["doors"][0]["openSchedules"]:
                if schedule["openScheduleID"] == variables["openScheduleID"]:
                    schedule["isEnabled"] = variables["enabled"]
            return self._respond(method, url, 200, {"data": {operation: True}})
        if operation == "doorLockScheduleEnabledSet":
            self.commands.append((operation, variables))
            for schedule in self.context["doorLockSchedules"]:
                if schedule["doorLockScheduleID"] == variables["doorLockScheduleID"]:
                    schedule["isEnabled"] = variables["enabled"]
            return self._respond(method, url, 200, {"data": {operation: True}})
        if operation == "doorLightScheduleEnabledSet":
            self.commands.append((operation, variables))
            for schedule in self.context["doorLightSchedules"]:
                if schedule["doorID"] == variables["doorID"]:
                    schedule["isEnabled"] = variables["enabled"]
            return self._respond(method, url, 200, {"data": {operation: True}})
        self.commands.append((variables["command"], variables["arguments"]))
        state = copy.deepcopy(self.door_state()) if self.lagging else self.door_state()
        if variables["command"] == "door_lock":
            state["doorLocked"] = 1 if variables["arguments"]["locked"] else 0
        elif variables["command"] == "force_open":
            # OPEN_COMMAND or CLOSED_COMMAND.
            state["doorActivityIndicator"] = 35 if variables["arguments"]["forceOpen"] else 36
        elif variables["command"] == "set_color":
            rgb = variables["arguments"]["rgbHex"]
            state["ledColor"] = {
                "red": int(rgb[0:2], 16),
                "green": int(rgb[2:4], 16),
                "blue": int(rgb[4:6], 16),
            }
        elif variables["command"] in SETTINGS:
            argument, state_field = SETTINGS[variables["command"]]
            state[state_field] = variables["arguments"][argument]
        else:
            return self._respond(
                method,
                url,
                200,
                {"errors": [{"message": f"unknown command {variables['command']}"}]},
            )
        return self._respond(method, url, 200, {"data": {"sendDoorCommand": True}})


@pytest.fixture
def pawport(aioclient_mock: AiohttpClientMocker) -> FakePawport:
    """Return the fake Pawport cloud, mounted."""
    fake = FakePawport()
    fake.install(aioclient_mock)
    return fake


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return an entry signed in with an emailed code (no stored password)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=USER_ID,
        data={CONF_EMAIL: EMAIL, CONF_AUTH_TOKEN: TOKEN, CONF_REFRESH_TOKEN: None},
    )


@pytest.fixture
def password_entry() -> MockConfigEntry:
    """Return an entry signed in with a stored password."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=USER_ID,
        data={
            CONF_EMAIL: EMAIL,
            CONF_AUTH_TOKEN: TOKEN,
            CONF_REFRESH_TOKEN: None,
            CONF_PASSWORD: PASSWORD,
        },
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add and set up a config entry."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
