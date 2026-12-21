"""Fail-closed private persistence; never overwrite unreadable controller state."""

from copy import deepcopy

from homeassistant.helpers.storage import Store


class ControlStore:
    def __init__(self, hass, key, seed=None):
        self.backend = Store(hass, 1, f"home_heating_optimisation.control.{key}")
        self._data = deepcopy(seed or {})
        self.ready = False

    async def async_load(self):
        data = await self.backend.async_load()
        if data is not None:
            if not isinstance(data, dict):
                raise ValueError("Invalid control store")
            self._data = data
        self.ready = True
        return self._data

    async def async_save(self, verify=()):
        """Write the whole store. Home Assistant only logs a disk error, so with ``verify``
        the file is read back (off the event loop): False when any of those keys is not in
        it as saved."""
        if not self.ready:
            raise ValueError("Control storage is not writable")
        wanted = {key: deepcopy(self._data.get(key)) for key in verify}
        try:
            await self.backend.async_save(deepcopy(self._data))
        except Exception:
            self.ready = False
            raise
        if not verify:
            return True
        try:
            saved = await self.backend.async_load()
            return all(saved.get(key) == value for key, value in wanted.items())
        except Exception:  # noqa: BLE001 - unreadable is the answer, not a fault here
            return False

    def without(self, keys):
        """The values stored under every key but these, for noticing a change."""
        return {k: v for k, v in self._data.items() if k not in keys}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value
