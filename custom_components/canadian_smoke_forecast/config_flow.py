"""Offline location configuration and identity-preserving reconfiguration."""
import asyncio
import hashlib

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_NAME
from homeassistant.core import callback

from ._vendor.canadian_smoke.client import query, now
from ._vendor.canadian_smoke.collector import CollectionPolicy
from ._vendor.canadian_smoke.models import Location
from ._vendor.canadian_smoke.storage import location_key
from .const import DOMAIN, MAX_LOCATIONS

# Flows that passed the capacity check but whose entries HA has not yet added.
PENDING = DOMAIN + '_pending_locations'


def validate_location(data: dict) -> Location:
    location = Location(data[CONF_LATITUDE], data[CONF_LONGITUDE])
    query(location, now(), now())  # Validate sampling box without HTTP.
    return location


def location_identity(location: Location) -> str:
    """Unique ID: a hash of the exact coordinates, so the ID does not reveal them."""
    return hashlib.sha256(location_key(location).encode()).hexdigest()


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def _duplicate(self, location, entry=None):
        return any(
            other.entry_id != (entry.entry_id if entry else None)
            and location_key(Location(other.data[CONF_LATITUDE], other.data[CONF_LONGITUDE])) == location_key(location)
            for other in self._async_current_entries(include_ignore=False)
        )

    def _at_capacity(self) -> bool:
        """Count every configured entry, disabled included, plus pending creations.

        A disabled entry can be re-enabled without this flow, so it keeps its slot.
        HA adds the new entry, then sets it up, and only then removes the finished
        flow. A reservation is held until async_remove so no slot is left uncounted,
        and it stops counting once its entry exists so no slot is counted twice.
        """
        entries = self._async_current_entries(include_ignore=False)
        configured = {entry.unique_id for entry in entries}
        reserved = self.hass.data.get(PENDING, set())
        pending = [
            flow for flow in self.hass.config_entries.flow.async_progress_by_handler(
                DOMAIN, include_uninitialized=True)
            if flow['flow_id'] in reserved and flow['flow_id'] != self.flow_id
            and flow['context'].get('unique_id') not in configured
        ]
        return len(entries) + len(pending) >= MAX_LOCATIONS

    def _capacity_abort(self):
        return self.async_abort(reason='too_many_locations', description_placeholders={
            'max_locations': str(MAX_LOCATIONS),
            'daily_requests': str(CollectionPolicy().daily_requests),
        })

    @callback
    def async_remove(self):
        self.hass.data.get(PENDING, set()).discard(self.flow_id)
        super().async_remove()

    async def async_step_user(self, user_input=None):
        if user_input is None and self._at_capacity():
            return self._capacity_abort()
        return await self._location_form('user', user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._location_form('reconfigure', user_input, self._get_reconfigure_entry())

    async def _location_form(self, step, user_input, entry=None):
        errors = {}
        if user_input is not None:
            try:
                location = validate_location(user_input)
            except (ValueError, TypeError, KeyError):
                errors['base'] = 'invalid_location'
            else:
                if self._duplicate(location, entry):
                    return self.async_abort(reason='already_configured')
                identity = location_identity(location)
                await self.async_set_unique_id(identity)
                name = str(user_input.get(CONF_NAME, '')).strip() or 'Smoke forecast'
                data = {CONF_NAME: name, CONF_LATITUDE: location.latitude, CONF_LONGITUDE: location.longitude}
                # Serialize against setup/unload; collection owns the inner cycle lock.
                async with self.hass.data.setdefault(DOMAIN + '_lifecycle_lock', asyncio.Lock()):
                    if self._duplicate(location, entry):
                        return self.async_abort(reason='already_configured')
                    if entry is None:
                        # Checked and reserved under the lock: overlapping flows
                        # cannot both claim the last slot.
                        if self._at_capacity():
                            return self._capacity_abort()
                        self.hass.data.setdefault(PENDING, set()).add(self.flow_id)
                        return self.async_create_entry(title=name, data=data)
                    coordinator = self.hass.data.get(DOMAIN)
                    if coordinator is None:
                        return self._save_entry(entry, identity, name, data)
                    async with coordinator._cycle_lock:
                        # No await from this final duplicate check through update.
                        if self._duplicate(location, entry):
                            return self.async_abort(reason='already_configured')
                        changed_location = location != Location(entry.data[CONF_LATITUDE], entry.data[CONF_LONGITUDE])
                        result = self._save_entry(entry, identity, name, data)
                        if changed_location:
                            # Keep lifecycle membership while preventing old-coordinate collection.
                            coordinator.relocate(entry.entry_id, location)
                        return result
        defaults = entry.data if entry else {
            CONF_LATITUDE: self.hass.config.latitude, CONF_LONGITUDE: self.hass.config.longitude,
        }
        return self.async_show_form(step_id=step, data_schema=vol.Schema({
            vol.Optional(CONF_NAME, default=entry.title if entry else 'Smoke forecast'): str,
            vol.Required(CONF_LATITUDE, default=defaults[CONF_LATITUDE]): vol.Coerce(float),
            vol.Required(CONF_LONGITUDE, default=defaults[CONF_LONGITUDE]): vol.Coerce(float),
        }), errors=errors, description_placeholders={'max_locations': str(MAX_LOCATIONS)})

    def _save_entry(self, entry, identity, name, data):
        return self.async_update_reload_and_abort(
            entry, unique_id=identity, title=name, data_updates=data,
            reload_even_if_entry_is_unchanged=False,
        )
