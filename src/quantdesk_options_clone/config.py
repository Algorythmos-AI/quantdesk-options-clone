"""Configuration: YAML files read from paths the caller passes, validated before anything runs.

No environment variable, no env file and no secret is read here (brief rule 2). A key this engine must never carry
(a feed name, an orders switch, an account block, any switch that changes what is real) is refused, not ignored.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import yaml
from quantdesk_core import contracts
from quantdesk_core.errors import FailClosedError

FORBIDDEN_KEYS: Final = frozenset(
    {
        "feed",
        "option",
        "stock",
        "orders",
        "account",
        "paper",
        "dry" + "_run",
        "dry" + "run",
        "mode",
        "alerts",
        "broker_stop",
        "quote_stale_flat_s",
        "research_arms",
        "preferred_keys",
        "fallback_keys",
    }
)
REQUIRED: Final = {
    "gateway": ("base_url", "intents_path", "heartbeat_path", "state_path", "reconcile_path", "key_id"),
    "market_data": ("base_url",),
    "api": ("base_url", "key_id", "alert_relay_url"),
    "names": ("expiry",),
    "feeds": ("quote_max_age_s", "max_skew_s", "poll_s", "blind_exit_s", "bar_stall_s", "bar_settle_s"),
    "gates": ("shock_pause_min", "halt_pause_min", "shock_bar_atr"),
    "exits": ("collar_pct", "blind_collar_pct", "protect_max_rerest", "exit_resend_s", "premium_stop_pct"),
}


class ConfigFileError(FailClosedError):
    """A configuration file that cannot be trusted."""


# The owner's account label: `<data>/owner/account.yaml`, mounted read-only from /srv/quantdesk/owner/options-clone.
ACCOUNT_FILE: Final = Path("owner") / "account.yaml"
ACCOUNT_REF_PATTERN: Final[str] = contracts.schema("intent")["$defs"]["account_ref"]["pattern"]


class _OneKeyLoader(yaml.SafeLoader):
    """Safe YAML that refuses a key given twice (plain YAML keeps the last one without a word)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(k, deep=deep) for k, _ in node.value]
        if len(keys) != len(set(map(str, keys))):
            raise yaml.constructor.ConstructorError(None, None, "a key given twice", node.start_mark)
        return super().construct_mapping(node, deep=deep)


def read_account_ref(data_dir: Path) -> str:
    """The `account_ref` every intent carries, from the owner's file `<data_dir>/owner/account.yaml`
    (`account_ref: <ref>`, one key). It is never baked into the image: the gateway refuses an intent whose ref is not its
    own. Missing, unreadable, malformed, or a ref that is not core's `account_ref` shape raises ConfigFileError. The
    rejected value is never put in the error: a ref that fails the shape may be an account number."""
    path = data_dir / ACCOUNT_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigFileError("ACCOUNT_FILE_MISSING", "owner/account.yaml") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigFileError("ACCOUNT_FILE_UNREADABLE", f"owner/account.yaml: {e.__class__.__name__}") from None
    try:
        raw = yaml.load(text, Loader=_OneKeyLoader)  # a SafeLoader subclass: no object tags
    except yaml.YAMLError:
        raise ConfigFileError("ACCOUNT_FILE_MALFORMED", "owner/account.yaml: not YAML") from None
    if not isinstance(raw, dict) or list(raw) != ["account_ref"]:
        raise ConfigFileError("ACCOUNT_FILE_MALFORMED", "owner/account.yaml: one key, account_ref") from None
    ref = raw["account_ref"]
    if not isinstance(ref, str) or not contracts.compile_pattern(ACCOUNT_REF_PATTERN).search(ref):
        raise ConfigFileError("ACCOUNT_REF_INVALID", "owner/account.yaml: not an account_ref label")
    return ref


def load_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ConfigFileError("CONFIG_UNREADABLE", f"{path.name}: {e.__class__.__name__}") from e
    if not isinstance(raw, dict):
        raise ConfigFileError("CONFIG_UNREADABLE", f"{path.name}: not a mapping")
    return raw


def _walk(x: Any, path: str = "") -> list[str]:
    bad: list[str] = []
    if isinstance(x, Mapping):
        for k, v in x.items():
            here = f"{path}.{k}" if path else str(k)
            if str(k) in FORBIDDEN_KEYS:
                bad.append(here)
            bad += _walk(v, here)
    elif isinstance(x, list):
        for i, v in enumerate(x):
            bad += _walk(v, f"{path}[{i}]")
    return bad


def validate(cfg: Mapping[str, Any]) -> None:
    """Raise ConfigFileError unless `cfg` holds every required key and no forbidden one."""
    bad = _walk(cfg)
    if bad:
        raise ConfigFileError("CONFIG_FORBIDDEN_KEY", ", ".join(sorted(bad)))
    for block, keys in REQUIRED.items():
        sect = cfg.get(block)
        if not isinstance(sect, Mapping):
            raise ConfigFileError("CONFIG_MISSING", block)
        missing = [k for k in keys if k not in sect]
        if missing:
            raise ConfigFileError("CONFIG_MISSING", f"{block}.{','.join(missing)}")
    if "account_ref" in cfg["gateway"]:  # the owner's file holds it (read_account_ref); never the image
        raise ConfigFileError("CONFIG_FORBIDDEN_KEY", "gateway.account_ref")
    if float(cfg["feeds"]["quote_max_age_s"]) > 5.0:
        raise ConfigFileError("CONFIG_QUOTE_AGE", "feeds.quote_max_age_s may not be above 5 seconds (H7)")
    if float(cfg["feeds"]["max_skew_s"]) > 2.0:
        raise ConfigFileError("CONFIG_SKEW", "feeds.max_skew_s may not be above 2 seconds")


def load_config(path: Path) -> dict[str, Any]:
    cfg = load_yaml(path)
    validate(cfg)
    return cfg
