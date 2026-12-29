"""Service action to book MySports courses."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .mysports_api import (
    MySportsAuthError,
    MySportsBookingError,
    MySportsConnectionError,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_BOOK_COURSE = "book_course"

# A trigger firing exactly when booking opens may be slightly early
MAX_WAIT_FOR_BOOKING_SECONDS = 60

BOOK_COURSE_SCHEMA = vol.Schema(
    {
        vol.Required("course_name"): cv.string,
        vol.Required("start"): cv.datetime,
        vol.Optional("studio_id"): vol.Coerce(int),
        vol.Optional("waiting_list", default=False): cv.boolean,
    }
)


def _parse_time(value: str) -> datetime:
    """Parse API times such as 2026-01-01T09:00:00.000+01:00[Europe/Berlin]."""
    return datetime.fromisoformat(value.split("[")[0])


def _find_studio(hass: HomeAssistant, studio_id: int | None) -> tuple[Any, dict]:
    """Return the API and studio to book in, by default the primary studio."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator = entry.runtime_data
        studios = sorted(coordinator.studios, key=lambda s: not s.get("primary"))
        for studio in studios:
            if studio_id is None or studio["id"] == studio_id:
                return coordinator.api, studio
    raise ServiceValidationError("No matching MySports studio is loaded")


async def _find_appointment(
    hass: HomeAssistant, api: Any, studio_id: int, name: str, start: datetime
) -> tuple[dict, dict]:
    """Return the course and slot with this name and start time."""
    day = dt_util.as_local(start)
    courses = await hass.async_add_executor_job(
        api.get_courses, day, day, [studio_id]
    )
    for course in courses:
        if course.get("name", "").strip().casefold() != name.strip().casefold():
            continue
        if course.get("appointmentStatus") == "CANCELED":
            continue
        for slot in course.get("slots", []):
            if (
                slot.get("studio", {}).get("id", studio_id) == studio_id
                and _parse_time(slot["startDateTime"]) == start
            ):
                return course, slot
    raise ServiceValidationError(
        f"No course '{name}' starting at {day:%Y-%m-%d %H:%M} found"
    )


def _result(course: dict, slot: dict, status: str) -> dict:
    return {
        "status": status,
        "course_name": course.get("name"),
        "start": _parse_time(slot["startDateTime"]).isoformat(),
        "appointment_id": course.get("id"),
        "booked_participants": course.get("bookedParticipants"),
        "max_participants": course.get("maxParticipants"),
    }


def _current_status(slot: dict) -> str | None:
    if slot.get("alreadyBooked"):
        return "booked"
    if slot.get("onWaitingList"):
        return "waiting_list"
    return None


async def _async_book(hass: HomeAssistant, data: dict) -> dict:
    api, studio = _find_studio(hass, data.get("studio_id"))
    name = data["course_name"]
    start = data["start"]
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)

    course, slot = await _find_appointment(hass, api, studio["id"], name, start)
    if status := _current_status(slot):
        return _result(course, slot, status)

    if not slot.get("bookable") and (opens := slot.get("earliestBookingDateTime")):
        wait = (_parse_time(opens) - dt_util.now()).total_seconds()
        if 0 < wait <= MAX_WAIT_FOR_BOOKING_SECONDS:
            await asyncio.sleep(wait + 1)
            course, slot = await _find_appointment(
                hass, api, studio["id"], name, start
            )
        elif wait > 0:
            raise ServiceValidationError(f"Booking for '{name}' opens at {opens}")
    if not slot.get("bookable"):
        raise ServiceValidationError(f"'{name}' is currently not bookable")

    target = "BOOKED"
    maximum = course.get("maxParticipants")
    if maximum and (course.get("bookedParticipants") or 0) >= maximum:
        if not data["waiting_list"]:
            raise ServiceValidationError(f"'{name}' is fully booked")
        if not course.get("waitingListActive"):
            raise ServiceValidationError(f"'{name}' is full and has no waiting list")
        target = "WAITING_LIST"

    error: Exception | None = None
    try:
        await hass.async_add_executor_job(
            api.book_course_appointment, course["id"], target, studio.get("tenant")
        )
    except (MySportsBookingError, MySportsConnectionError) as err:
        error = err

    # Trust what MySports reports afterwards, also if the answer got lost
    course, slot = await _find_appointment(hass, api, studio["id"], name, start)
    if status := _current_status(slot):
        return _result(course, slot, status)
    raise HomeAssistantError(
        f"Booking '{name}' failed: {error or 'MySports does not list the booking'}"
    )


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the MySports actions."""
    lock = asyncio.Lock()

    async def async_book_course(call: ServiceCall) -> ServiceResponse:
        async with lock:
            try:
                result = await _async_book(hass, call.data)
            except (MySportsAuthError, MySportsConnectionError) as err:
                raise HomeAssistantError(f"MySports: {err}") from err
        _LOGGER.info("Course booking: %s", result)
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is ConfigEntryState.LOADED:
                await entry.runtime_data.bookings_coordinator.async_request_refresh()
        return result

    hass.services.async_register(
        DOMAIN,
        SERVICE_BOOK_COURSE,
        async_book_course,
        schema=BOOK_COURSE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
