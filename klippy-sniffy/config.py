"""klippy-sniffy configuration: defaults, JSON file, and environment overrides.

Precedence (highest first): CLI flags, environment variables, JSON file,
built-in defaults. Everything here is a plain dict so it can be unit-tested
without starting a server.
"""

import json
import os

# name: (start MHz, stop MHz, bin width Hz, button label)
PRESETS = {
    "full": (1, 6000, 1_000_000, "All 1–6000 MHz"),
    "fm": (87, 108, 20_000, "FM radio"),
    "airband": (118, 137, 12_500, "Airband"),
    "ham2m": (144, 146, 5_000, "2 m ham"),
    "dab": (174, 240, 25_000, "DAB radio"),
    "ism433": (430, 440, 10_000, "433 MHz gadgets"),
    "tv": (470, 694, 100_000, "Freeview TV"),
    "ism868": (863, 870, 10_000, "868 MHz gadgets"),
    "adsb": (1080, 1100, 50_000, "ADS-B planes"),
    "cell": (690, 2700, 1_000_000, "Mobile phones"),
    "fiveg": (3400, 3800, 1_000_000, "5G"),
    "wifi24": (2400, 2500, 100_000, "2.4 GHz"),
    "wifi5": (5150, 5900, 1_000_000, "5 GHz Wi-Fi"),
}

DEFAULTS = {
    "host": "127.0.0.1",  # localhost only: the server has no authentication
    "port": 8080,
    "model": "qwen3.5:9b",
    "fallback_model": "qwen3.5:4b",  # used only if the primary model errors before replying
    "ollama_url": "http://127.0.0.1:11434",
    "location": "London, England",
    "regions": ["eu", "us"],
    "ai_enabled": True,
    "cache_ttl": 60,  # seconds; identical repeated questions reuse the cached reply
    "peak_history": 60,  # number of peak snapshots kept for /api/peaks/history
}

def _bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.lower() in ("1", "true", "yes", "on"):
            return True
        if value.lower() in ("0", "false", "no", "off"):
            return False
    raise ValueError("not a boolean: %r" % (value,))


# JSON key -> (env var, type). Env values always arrive as strings.
_ENV = {
    "host": ("KLIPPY_HOST", str),
    "port": ("KLIPPY_PORT", int),
    "model": ("KLIPPY_MODEL", str),
    "fallback_model": ("KLIPPY_FALLBACK_MODEL", str),
    "ollama_url": ("KLIPPY_OLLAMA_URL", str),
    "location": ("KLIPPY_LOCATION", str),
    "ai_enabled": ("KLIPPY_AI_ENABLED", _bool),
    "cache_ttl": ("KLIPPY_CACHE_TTL", int),
    "peak_history": ("KLIPPY_PEAK_HISTORY", int),
}


def is_loopback(host):
    return host in ("127.0.0.1", "::1", "localhost")


def load_config(path=None, environ=None):
    """Return DEFAULTS merged with a JSON file (if given) and environment."""
    environ = os.environ if environ is None else environ
    cfg = dict(DEFAULTS)
    cfg["regions"] = list(DEFAULTS["regions"])
    if path:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("config file must contain a JSON object")
        unknown = sorted(set(data) - set(DEFAULTS))
        if unknown:
            raise ValueError("unknown config keys: %s" % ", ".join(unknown))
        for key, value in data.items():
            cfg[key] = list(value) if key == "regions" else value
    for key, (env_name, cast) in _ENV.items():
        if env_name in environ:
            cfg[key] = cast(environ[env_name])
    if not isinstance(cfg["regions"], list) or not cfg["regions"]:
        raise ValueError("regions must be a non-empty list")
    if not 1 <= int(cfg["port"]) <= 65535:
        raise ValueError("port must be 1-65535")
    return cfg


def apply_cli(cfg, **overrides):
    """Apply non-None CLI overrides (None means the flag was not given)."""
    out = dict(cfg)
    for key, value in overrides.items():
        if value is not None:
            out[key] = value
    return out
