"""python -m hearth.sentry            run the sentry
python -m hearth.sentry --check     read the config and say what it will do (no network)
python -m hearth.sentry --discover  list the camera and motion entities Home Assistant has (read-only)
python -m hearth.sentry --print-config | --print-env | --print-unit    text to install it by hand"""

import argparse
import logging
import sys
import time
from typing import List, Optional

from . import render
from .config import ConfigError, load_config


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hearth.sentry", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="config file (default: $SENTRY_CONFIG, ./sentry.json, /config/sentry.json)")
    ap.add_argument("--check", action="store_true", help="validate the config and print what it will do; no network")
    ap.add_argument("--discover", action="store_true", help="list Home Assistant's camera entities and motion-looking sensors, then exit")
    ap.add_argument("--print-config", action="store_true", help="print an example config")
    ap.add_argument("--print-env", action="store_true", help="print an example environment file")
    ap.add_argument("--print-unit", action="store_true", help="print the systemd unit")
    ap.add_argument("--python", default="/opt/hearth/venv/bin/python", help="with --print-unit: the interpreter that has hearth installed")
    ap.add_argument("--user", default="hearth", help="with --print-unit: the service user")
    a = ap.parse_args(argv)

    if a.print_config:
        sys.stdout.write(render.render_example_config())
        return 0
    if a.print_env:
        sys.stdout.write(render.render_env_example())
        return 0
    if a.print_unit:
        sys.stdout.write(render.render_unit(python=a.python, user=a.user))
        return 0

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [Sentry] %(message)s")
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        for p in e.problems:
            print("config error: %s" % p, file=sys.stderr)
        return 2

    from .daemon import Sentry, describe
    if a.check:
        for line in describe(cfg):
            print(line)
        return 0
    if not cfg.ha_token:
        print("HASS_TOKEN is not set: the sentry cannot talk to Home Assistant (a long-lived access token, in the environment).", file=sys.stderr)
        return 2
    if a.discover:
        from .ha import HomeAssistant
        ha = HomeAssistant(cfg.ha_url, cfg.ha_token)
        cams = ha.camera_entities()
        if not cams:
            print("No camera entities came back from %s (wrong address or token?)." % cfg.ha_url)
            return 1
        print("Cameras (put the ids under \"cameras\" in the config; power: mains | battery | solar):")
        for c in cams:
            print("  %-45s %s" % (c["id"], c["name"]))
        print("\nEntities that look like motion, detection or battery readings (use them as \"triggers\" / \"battery_sensor\"):")
        for e in ha.sensor_candidates():
            print("  " + e)
        return 0
    waited = 0
    while not cfg.cameras:                         # a fresh Docker install starts before anyone has listed a camera: wait, do not crash-loop
        if waited % 600 == 0:
            print("No cameras are configured, so there is nothing to watch yet. Add Home Assistant camera entity ids to the config "
                  "(python -m hearth.sentry --discover lists them); this checks again every 30 seconds.", file=sys.stderr, flush=True)
        time.sleep(30)
        waited += 30
        try:
            cfg = load_config(a.config)
        except ConfigError as e:
            print("config error: %s" % "; ".join(e.problems), file=sys.stderr, flush=True)
    Sentry(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
