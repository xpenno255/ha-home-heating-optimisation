"""One way to hear that Home Assistant is stopping."""

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HassJob, callback


@callback
def async_listen_stop(hass, listener, event_type=EVENT_HOMEASSISTANT_STOP):
    """Run *listener* once at the stop; the returned function may also be called after that.

    What stops with Home Assistant also stops when the integration is unloaded, and drops
    its listeners either way. Home Assistant logs an error when a one-time listener that has
    already run is dropped again.
    """
    job = HassJob(listener)
    waiting = True

    @callback
    def stopping(event):
        nonlocal waiting
        waiting = False
        hass.async_run_hass_job(job, event)

    remove = hass.bus.async_listen_once(event_type, stopping)

    @callback
    def unsubscribe():
        nonlocal waiting
        if waiting:
            waiting = False
            remove()

    return unsubscribe
