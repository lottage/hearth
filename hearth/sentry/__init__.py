"""Wildlife & presence sentry (optional): watches Home Assistant cameras with a vision model and records who and what it saw.

Works with any camera Home Assistant can show a picture of. Everything about the house (camera entity ids, motion entities, battery
sensors, optional services) comes from a config file; nothing is written in code. Tapo extras (SD-card clips, push alerts) switch on only
when the Tapo integration is there. Run it with `python -m hearth.sentry` (see the Hearth README). It is a separate process from the
cockpit and imports nothing from StoneSage: it needs only Pillow and the standard library (websockets for the event stream, redis if you
ask for Valkey).
"""

__all__ = ["config", "daemon", "ha", "net", "profiles", "render", "sinks", "tapo", "vision"]
