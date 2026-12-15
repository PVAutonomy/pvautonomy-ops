"""YAML Generator for per-device firmware configs (P3-12-001).

Wraps the logic from esphome/generator/generate_from_registry.py to produce
device-specific ESPHome YAML content as a string (no disk write).
The YAML is then sent to the Builder App for compilation.

Ref: WORKER-PROMPT-P3-12-001, Phase A2.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml

from .const import TIER_ORDER, TIER_STANDARD
from .defs_paths import resolve_base_dir, resolve_registry_root
from .device_id import compute_node_name

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tier filter (EPIC-010 Tiering v1.1)
# ---------------------------------------------------------------------------

def _tier_of(reg: dict) -> str:
    """Return the tier of a registry entity, defaulting to 'standard'.

    EC-2: Raises YamlGenerationError for unknown tier values — prevents silent
    pass-through of typos/bad registry data (e.g. tier: "expert").
    """
    raw = reg.get("tier", TIER_STANDARD)
    if raw not in TIER_ORDER:
        raise YamlGenerationError(
            f"Unknown tier '{raw}' on entity '{reg.get('id', '?')}'. "
            f"Valid tiers: {list(TIER_ORDER)}. Fix the registry JSON."
        )
    return raw


def _should_emit(reg: dict, selected_tier: str) -> bool:
    """Return True if this entity should be emitted for the selected tier.

    Tier hierarchy: standard (0) < extended (1) < unsafe (2).
    An entity is emitted when its tier rank <= the selected tier rank.
    Entities without a 'tier' field default to 'standard' (backwards-compatible).

    ``generator_skip: true`` is a hard block that suppresses emission
    regardless of tier. Use it for known-dangerous or semantically invalid
    mappings that must never reach firmware until explicitly repaired.

    EC-1: Unknown/invalid selected_tier silently falls back to 'standard' (fail-closed).
    A warning is logged so the caller is alerted without crashing.
    """
    if reg.get("generator_skip", False):
        _LOGGER.debug(
            "Generator skip: suppressing entity %s via registry flag",
            reg.get("id", "?"),
        )
        return False

    entity_rank = TIER_ORDER[_tier_of(reg)]  # _tier_of() already validated
    if selected_tier not in TIER_ORDER:
        _LOGGER.warning(
            "Unknown selected_tier '%s'; defaulting to 'standard' (fail-closed).",
            selected_tier,
        )
        selected_rank = 0
    else:
        selected_rank = TIER_ORDER[selected_tier]
    return entity_rank <= selected_rank


# ---------------------------------------------------------------------------
# Version gating (EPIC-010 vNext: Version-aware Registry)
# ---------------------------------------------------------------------------

def _version_ok(reg: dict, modbus_version: int | None) -> bool:
    """Return True if this entity passes version gating.

    If the entity has no min/max_modbus_version fields it is version-agnostic
    and always passes.  If modbus_version is None (unknown), any entity with
    version constraints is suppressed (fail-safe).
    """
    min_ver = reg.get("min_modbus_version")
    max_ver = reg.get("max_modbus_version")
    if min_ver is None and max_ver is None:
        return True  # version-agnostic
    if modbus_version is None:
        return False  # unknown device version → suppress version-gated entities
    if min_ver is not None and modbus_version < min_ver:
        return False
    if max_ver is not None and modbus_version > max_ver:
        return False
    return True


def _effective_tier(selected_tier: str, map_confirmed: bool) -> str:
    """Degrade tier to 'standard' only when map evidence is contradictory.

    TASK-20260327: The boolean ``map_confirmed`` now encodes a tri-state
    contract from the Config Flow:

    - ``True``  — map evidence is either *confirmed* (anchors pass) or
      *unknown* (no pre-build evidence available).  Both cases preserve
      the customer's tier choice.
    - ``False`` — map evidence is *contradictory* (anchors out of range,
      HR73 unparseable).  Non-standard tiers must be downgraded.

    This is a secondary safety net; the Config Flow already blocks
    contradictory evidence before reaching the build.
    """
    if selected_tier != TIER_STANDARD and not map_confirmed:
        _LOGGER.warning(
            "Map evidence contradictory — degrading tier from '%s' to 'standard' (fail-closed).",
            selected_tier,
        )
        return TIER_STANDARD
    return selected_tier

# Firmware-definition data locations are resolved by the shared resolver
# (bundle-only, fail-closed) — see defs_paths.py.


class _LiteralStr(str):
    """A string that must render as a YAML literal block (``|-``)."""


def _literal_representer(dumper: yaml.Dumper, data: _LiteralStr):
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="|")


class _PvaDumper(yaml.Dumper):
    """Default dumper plus literal-block rendering for :class:`_LiteralStr`.

    Behaviour is identical to ``yaml.Dumper`` for every other type, so adding
    it changes no existing output.
    """


_PvaDumper.add_representer(_LiteralStr, _literal_representer)


class YamlGenerationError(Exception):
    """YAML generation failed."""


def generate_device_yaml(
    *,
    model: str,
    site: str,
    number: str | int,
    registry_file: str,
    mac_suffix: str | None = None,
    version: str | None = None,
    selected_tier: str = TIER_STANDARD,
    modbus_version: int | None = None,
    map_confirmed: bool = False,
    esphome_base_path: Path | None = None,
    registry_root: Path | None = None,
) -> str:
    """Generate device-specific ESPHome YAML content.

    This produces the YAML content as a string — it does NOT write to disk.
    The content is sent to the Builder App for compilation.

    Args:
        model: Inverter model slug (e.g. "sph10k")
        site: Installation location (e.g. "haus")
        number: Device number (e.g. "02" or 2)
        registry_file: Relative path to registry JSON (e.g. "growatt/sph/sph10k.json")
        mac_suffix: 6-char hex MAC suffix for device-specific secrets (e.g. "2eb1e4")
        version: Firmware version string (optional)
        selected_tier: Tier gate — "standard" | "extended" | "unsafe" (default: "standard").
            Only entities with tier <= selected_tier are emitted. Entities without a
            'tier' field default to "standard" (backwards-compatible).
        modbus_version: HR73 value read from device (None if unknown/fresh install).
            Used for version-gated entities (min/max_modbus_version in registry).
        map_confirmed: Tri-state-compatible safety flag from the Config Flow.
            True means the map evidence is either confirmed or currently unknown.
            False means the evidence is contradictory, so extended/unsafe
            entities are suppressed fail-closed.
        esphome_base_path: Override path to esphome/ directory
        registry_root: Override path to inverter-registry/ directory

    Returns:
        Complete ESPHome YAML content as string (ready for compilation).

    Raises:
        YamlGenerationError: If generation fails.
    """
    node_name = compute_node_name(model, site, number)
    _LOGGER.info(
        "Generating YAML for node: %s (registry: %s, tier: %s, "
        "modbus_version: %s, map_confirmed: %s)",
        node_name, registry_file, selected_tier, modbus_version, map_confirmed,
    )

    try:
        # 1. Load Production Base
        base = _load_production_base(esphome_base_path)

        # 2. Load Registry
        registry = _load_registry(registry_file, registry_root)

        # 3. Update device info
        _update_device_info(base, node_name, registry, version)

        # 4. Inject substitutions (API key, OTA password via !secret)
        _inject_substitutions(base, node_name, registry, mac_suffix)

        # 5. Production network (own-network Wi-Fi via !secret) + logging
        _apply_production_network_and_logging(base)

        # 6. Modbus UART
        _add_modbus_uart(base, registry)

        # 7. Modbus Controller
        _add_modbus_controller(base, registry)

        # 8. Registers (sensors, numbers, switches) — filtered by tier + version
        _add_registers(
            base, registry,
            selected_tier=selected_tier,
            modbus_version=modbus_version,
            map_confirmed=map_confirmed,
        )

        # 8a. Slow controller for the rarely read settings (#396)
        _add_slow_controller(base)

        # 8b. Read-back transactions for controls that opt in (PD-17/C2)
        _add_readback_transactions(base, registry)

        # 8c. Write sequences for controls that carry one (A-2c GO-2b)
        _add_write_sequences(base, registry)

        # 9. Render to YAML string
        yaml_content = yaml.dump(
            base, Dumper=_PvaDumper, default_flow_style=False,
            sort_keys=False, allow_unicode=True
        )

        # 10. Post-render: __SECRET_xxx__ → !secret xxx
        yaml_content = _patch_secret_tokens(yaml_content)

        _LOGGER.info(
            "YAML generated: %d lines, %d sensors, %d numbers, %d switches, %d selects",
            yaml_content.count("\n"),
            len(base.get("sensor", [])),
            len(base.get("number", [])),
            len(base.get("switch", [])),
            len(base.get("select", [])),
        )
        return yaml_content

    except Exception as exc:
        msg = f"YAML generation failed for {node_name}: {exc}"
        _LOGGER.error(msg)
        raise YamlGenerationError(msg) from exc


# ---------------------------------------------------------------------------
# Internal helpers — mirrored from generate_from_registry.py
# ---------------------------------------------------------------------------

def _load_production_base(base_path: Path | None = None) -> dict[str, Any]:
    """Load edge101-production-base.yaml."""
    if base_path is None:
        base_path = resolve_base_dir()

    path = base_path / "edge101-production-base.yaml"
    if not path.exists():
        raise YamlGenerationError(f"Production base not found: {path}")

    # Use a custom loader that treats !secret and !include as plain strings
    # (ESPHome tags are not standard YAML — safe_load would reject them)
    class _ESPHomeLoader(yaml.SafeLoader):
        pass

    for tag in ("secret", "include", "lambda", "extend"):
        _ESPHomeLoader.add_constructor(
            f"!{tag}",
            lambda loader, node, t=tag: f"__{t.upper()}_{loader.construct_scalar(node)}__",  # type: ignore[arg-type]
        )

    with open(path) as fh:
        try:
            data = yaml.load(fh, Loader=_ESPHomeLoader)  # noqa: S506
        except yaml.YAMLError as exc:
            raise YamlGenerationError(
                f"Production base YAML parse error: {exc}"
            ) from exc
    if not isinstance(data, dict):
        raise YamlGenerationError(
            f"Production base YAML is empty or malformed: {path}"
        )
    return data


def _load_registry(
    registry_file: str, registry_root: Path | None = None
) -> dict[str, Any]:
    """Load inverter registry JSON."""
    if registry_root is None:
        registry_root = resolve_registry_root()

    path = registry_root / registry_file
    if not path.exists():
        raise YamlGenerationError(f"Registry file not found: {path}")

    with open(path) as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise YamlGenerationError(
            f"Registry file is not a valid JSON object: {path}"
        )
    return data


#: Lowest ESPHome the generated device YAML declares: 2026.11.1, the version
#: tested on the bench Edge101 (operator decision 2026-12-06). The write
#: sequences use ESPHome's entity write helpers (``item->write_*``), which
#: 2026.8.2 does not have. An older requirement lies below it:
#: ``modbus.turnaround_time`` for Modbus pacing, which ESPHome before 2026.3
#: rejects as an invalid option (issues #259, PR #264).
#:
#: Kept in step with ``esphome_min_version`` in
#: ``firmware-defs/defs-manifest.json``, ``min_version`` in the production
#: base, and the standalone generator.
ESPHOME_MIN_VERSION = "2026.11.1"

#: Lowest ESPHome the code emitted by :func:`_add_readback_transactions` was
#: compiled with (2026.9 and 2026.10 were not checked). Declaring a floor below
#: this could ship YAML that does not compile, so the two are coupled
#: fail-closed at generation time rather than trusted to stay in step by hand.
READBACK_MIN_ESPHOME = "2026.11.1"


def _version_tuple(v: str) -> tuple[int, ...]:
    """``"2026.8.0"`` -> ``(2026, 8, 0)`` for ordering comparisons."""
    return tuple(int(part) for part in v.split("."))


def _update_device_info(
    config: dict, device_name: str, registry: dict, version: str | None
) -> None:
    """Set ESPHome device metadata."""
    # Defensive: ensure 'esphome' is a dict (yaml.safe_load returns None for empty keys)
    if not isinstance(config.get("esphome"), dict):
        config["esphome"] = {}
    config["esphome"]["name"] = device_name
    config["esphome"]["name_add_mac_suffix"] = False
    # Fail closed, same rule as _apply_modbus_pacing: set unconditionally so a
    # base template without the key — or with a lower one — cannot produce
    # output that compiles on an ESPHome too old for modbus.turnaround_time
    # (issues #259, PR #264). Without it the user meets
    # "[turnaround_time] is an invalid option" with nothing pointing at the
    # version; with it ESPHome names the floor itself. Issue #270.
    config["esphome"]["min_version"] = ESPHOME_MIN_VERSION
    # TASK-20260522B: do NOT bake an absolute build_path. This YAML is
    # authoritative under build_contract=yaml_authority and shipped verbatim
    # to the remote GitHub Actions runner, where an HAOS/add-on path like
    # /data/build/<name> is not writable (PermissionError). Omitting
    # build_path lets each environment use its own writable default — the
    # remote runner uses its workspace default, and the local ESPHome add-on
    # (config_flow-written YAML) already defaults to /data/build/<name>, so
    # there is no behaviour change locally.

    manufacturer = registry.get("manufacturer", "Unknown")
    model_data = registry.get("model", "Unknown")
    model = model_data.get("name", "Unknown") if isinstance(model_data, dict) else str(model_data)

    # CRITICAL: friendly_name controls HA entity ID prefix.
    # Must be node-identity-based so entity IDs match 3-layer convention:
    #   sph10k_haus_02_* (from "sph10k-haus-02")
    # NOT model-based ("PVAutonomy SPH10000TL3-BH" → pvautonomy_sph10000tl3_bh_*)
    # See BLOCKER-REPORT-entity-naming-convention-violation.md
    friendly = device_name.replace("-", " ").title()  # "sph10k-haus-02" → "Sph10K Haus 02"
    config["esphome"]["friendly_name"] = friendly
    config["esphome"]["comment"] = f"PVAutonomy Edge101 - {manufacturer} {model}"

    # CRITICAL: project block MUST always be set so HA Device Registry
    # registers manufacturer="PVAutonomy", model="Edge101".
    # Without this, ESPHome defaults to "Espressif"/"esp32dev" and
    # pvautonomy_ops discovery cannot find the device.
    config["esphome"]["project"] = {
        "name": "PVAutonomy.Edge101",
        "version": version or "v1.0.0",
    }


def _inject_substitutions(
    config: dict, device_name: str, registry: dict, device_id: str | None
) -> None:
    """Inject substitutions for Production Base."""
    config.setdefault("substitutions", {})
    config["substitutions"]["devicename"] = device_name
    config["substitutions"]["friendly_name"] = config["esphome"]["friendly_name"]
    config["substitutions"]["comment"] = config["esphome"]["comment"]

    # API encryption key (device-specific via !secret)
    # Defensive: ensure api.encryption dict chain exists
    # (yaml.safe_load returns None for bare `api:` or `encryption:` keys)
    if not isinstance(config.get("api"), dict):
        config["api"] = {}
    if not isinstance(config["api"].get("encryption"), dict):
        config["api"]["encryption"] = {}

    # Resolve MAC suffix once, used for both API key and OTA password
    suffix: str | None = None
    if device_id:
        from .mac_utils import InvalidMACError, canonical_mac_last6
        try:
            suffix = canonical_mac_last6(device_id)
        except InvalidMACError as exc:
            raise YamlGenerationError(
                f"Invalid mac_suffix for secret naming: {exc}"
            ) from exc
        config["api"]["encryption"]["key"] = f"__SECRET_edge101_api_key_{suffix}__"
    else:
        # Self-build path (#240): no MAC is known here, but the node name is,
        # and it is unique within an installation. Binding the secret names to
        # it keeps two self-built devices from resolving the *same* API key
        # and the *same* OTA password out of one shared secrets.yaml — which
        # is what the generic names used to do, and what the Alpha guide had
        # to warn about.
        config["api"]["encryption"]["key"] = (
            f"__SECRET_api_encryption_key_{device_name}__"
        )

    # OTA password (device-specific via !secret)
    ota_secret = (
        f"__SECRET_edge101_ota_password_{suffix}__"
        if suffix
        else f"__SECRET_ota_password_{device_name}__"
    )

    if not config.get("ota"):
        config["ota"] = []

    if isinstance(config["ota"], list):
        esphome_ota = next(
            (e for e in config["ota"] if e.get("platform") == "esphome"), None
        )
        if esphome_ota is None:
            esphome_ota = {"platform": "esphome"}
            config["ota"].append(esphome_ota)
        esphome_ota["password"] = ota_secret
    elif isinstance(config["ota"], dict):
        config["ota"]["password"] = ota_secret


def _apply_production_network_and_logging(config: dict) -> None:
    """Production network + logging for the generated device YAML.

    Wi-Fi follows the ESPHome convention: the device joins the user's own
    network using ``!secret wifi_ssid`` / ``!secret wifi_password`` from their
    own ESPHome ``secrets.yaml``. The generator emits *references* only and
    never a credential value.

    Deliberately NOT emitted (ADR-0005 / PD-14; master-todo F-19):

    * ``wifi.ap`` — a fallback AP keyed with a shared, class-wide password is
      a universal default credential in every released image;
    * ``captive_portal`` — an unauthenticated credential-submit surface;
    * ``web_server`` — an unauthenticated read/control surface on port 80.

    This function is the primary site for that guarantee. Cleaning the base
    templates alone is **not** sufficient, because it rewrites ``wifi:``
    unconditionally and previously injected the fallback AP regardless of what
    the base contained. The removals below are therefore fail-closed: a stale
    or third-party base template cannot reintroduce those surfaces, nor the
    ``wifi_fallback_password`` substitution literal, into generated output.
    """
    config["wifi"] = {
        "ssid": "__SECRET_wifi_ssid__",
        "password": "__SECRET_wifi_password__",
    }

    for key in ("captive_portal", "web_server", "improv_serial"):
        config.pop(key, None)

    if isinstance(config.get("substitutions"), dict):
        config["substitutions"].pop("wifi_fallback_password", None)

    # Defensive: bare `button:` in YAML → None, not a list
    if "button" in config and isinstance(config.get("button"), list):
        config["button"] = [
            btn for btn in config["button"]
            if isinstance(btn, dict) and btn.get("name") != "Restart after manifest URL change"
        ]
        if not config["button"]:
            del config["button"]
    elif "button" in config and config["button"] is None:
        del config["button"]

    # Defensive: bare `logger:` in YAML → None, not a dict
    if not isinstance(config.get("logger"), dict):
        config["logger"] = {}
    config["logger"]["baud_rate"] = 0
    config["logger"]["level"] = "DEBUG"


def _get_protocol_config(registry: dict) -> dict:
    """Extract protocol config from registry.

    Schema-B uses 'protocol' key with 'slave_id', 'baud_rate', etc.
    Legacy schemas may use 'modbus' key with 'slave_address'.
    """
    proto = registry.get("protocol")
    if isinstance(proto, dict) and proto:
        return {
            "baud_rate": proto.get("baud_rate", 9600),
            "slave_address": proto.get("slave_id", proto.get("slave_address", 1)),
            "parity": proto.get("parity", "NONE"),
            "data_bits": proto.get("data_bits", 8),
            "stop_bits": proto.get("stop_bits", 1),
        }
    # Fallback: legacy 'modbus' key
    modbus = registry.get("modbus")
    return modbus if isinstance(modbus, dict) else {}


def _add_modbus_uart(config: dict, registry: dict) -> None:
    """Add UART for Modbus RTU."""
    modbus_config = _get_protocol_config(registry)
    uart = {
        "id": "uart_modbus",
        "baud_rate": modbus_config.get("baud_rate", 9600),
        "tx_pin": 17,
        "rx_pin": 36,
        "stop_bits": modbus_config.get("stop_bits", 1),
    }
    parity = modbus_config.get("parity", "NONE")
    if parity and str(parity).upper() != "NONE":
        uart["parity"] = parity
    config["uart"] = [uart]


def _add_modbus_controller(config: dict, registry: dict) -> None:
    """Add Modbus controller.

    Command spacing lives on the ``modbus`` component: ESPHome 2026.8 ignores
    ``modbus_controller.command_throttle`` (removal announced for 2027.2), so
    a config still carrying it silently paces at the 600 ms ``modbus`` default
    — measured twice as too slow for the 18-transaction SPH cycle against
    ``update_interval: 10s`` (baseline 2026-08-25: 10.80 s; P1b bench
    2026-08-26: 11,694 ms), while the deployed 200 ms passes with headroom
    (3.65 s / 4,531 ms). Issue #259. Bench-validated 2026-08-31: pacing lands
    as predicted (248 ms gap incl. RTT); the remaining cycle-budget question
    is the 2026.8 span refactor's 29-transaction poll plan (issue #265), not
    this pacing value.

    This function is the primary site (compare
    _apply_production_network_and_logging): it overwrites both blocks
    wholesale, so a stale base template that still carries command_throttle
    cannot leak it into generated output, and turnaround_time is always
    emitted.
    """
    modbus_config = _get_protocol_config(registry)
    config["modbus"] = [
        {
            "id": "modbus1",
            "uart_id": "uart_modbus",
            "flow_control_pin": 16,
            "turnaround_time": "200ms",
        }
    ]
    config["modbus_controller"] = [
        {
            "id": "inverter",
            "address": modbus_config.get("slave_address", 1),
            "modbus_id": "modbus1",
            "update_interval": "10s",
        }
    ]


#: Second ``modbus_controller`` for the settings that change rarely (#396).
#: From ESPHome 2026.9.0 ``skip_updates`` has no effect; ESPHome's own warning
#: names a second controller with the same address and a slower interval as
#: the replacement. It works on 2026.8 too: the hub gives a response
#: to the command that waits for it (``modbus.cpp``
#: ``process_modbus_server_frame``, 2026.8.2 and 2026.11.1), not to every
#: device with that address.
SLOW_CONTROLLER_ID = "inverter_slow"
SLOW_UPDATE_INTERVAL = "300s"


def _poll_controller(reg: dict, default_skip: int) -> str:
    """The controller that polls a registry entry.

    ``skip_updates: 0`` in the registry means every cycle. Any other value
    (and ``default_skip`` without one) means the slow controller; the number
    itself is no longer emitted.
    """
    return "inverter" if reg.get("skip_updates", default_skip) == 0 else SLOW_CONTROLLER_ID


def _add_slow_controller(config: dict) -> None:
    """Add the slow controller if an emitted entity uses it (#396).

    ``on_online`` of the fast controller refreshes the slow one, so after the
    inverter comes back the settings do not wait for the next slow poll.

    Known limit, accepted by the operator on 2026-12-01 (#396): each controller
    counts its own unanswered commands, but the fifth in a row drops the queued
    frames of the whole address (``clear_tx_queue_for_address``). So
    unanswered commands of one controller can drop a queued write or read-back
    of the other; for a write ESPHome logs "Write not sent" and does not repeat
    it. With one controller a queued write is lost the same way; new is only
    that answers to one controller do not reset the count of the other.
    """
    used = any(
        isinstance(e, dict) and e.get("modbus_controller_id") == SLOW_CONTROLLER_ID
        for key in ("sensor", "number", "switch", "select")
        for e in (config.get(key) or [])
    )
    if not used:
        return
    fast = config["modbus_controller"][0]
    fast["on_online"] = {
        "then": [{"delay": "1s"}, {"component.update": SLOW_CONTROLLER_ID}]
    }
    config["modbus_controller"].append({
        "id": SLOW_CONTROLLER_ID,
        "address": fast["address"],
        "modbus_id": fast["modbus_id"],
        "update_interval": SLOW_UPDATE_INTERVAL,
    })


def _add_registers(
    config: dict,
    registry: dict,
    selected_tier: str = TIER_STANDARD,
    modbus_version: int | None = None,
    map_confirmed: bool = False,
) -> None:
    """Add tier+version-filtered registers from registry (Schema-B).

    Emit decision: TierGate AND VersionGate AND (tier != standard → MapConfirmed).
    - TierGate: entity tier <= effective_tier (EPIC-010 Tiering v1.1)
    - VersionGate: min/max_modbus_version satisfied (EPIC-010 vNext)
    - MapConfirmed: anchors verified; if False and tier != standard, tier degrades
      to 'standard' (fail-closed per Version-aware Registry strategy).
    """
    tier = _effective_tier(selected_tier, map_confirmed)
    regs = registry.get("registers")
    if not isinstance(regs, dict):
        regs = {}
    _raw_sensors = regs.get("sensors")
    sensors: list = _raw_sensors if isinstance(_raw_sensors, list) else []
    _raw_numbers = regs.get("numbers")
    numbers: list = _raw_numbers if isinstance(_raw_numbers, list) else []
    _raw_switches = regs.get("switches")
    switches: list = _raw_switches if isinstance(_raw_switches, list) else []
    _raw_selects = regs.get("selects")
    selects: list = _raw_selects if isinstance(_raw_selects, list) else []

    # Ensure target lists exist in config (may be None from bare YAML keys)
    if not isinstance(config.get("sensor"), list):
        config["sensor"] = []
    if not isinstance(config.get("number"), list):
        config["number"] = []
    if not isinstance(config.get("switch"), list):
        config["switch"] = []
    if not isinstance(config.get("select"), list):
        config["select"] = []

    for s in sensors:
        if not isinstance(s, dict):
            continue
        if not _should_emit(s, tier):
            _LOGGER.debug("Tier gate: skipping sensor %s (tier=%s > effective=%s)",
                          s.get("id", "?"), _tier_of(s), tier)
            continue
        if not _version_ok(s, modbus_version):
            _LOGGER.debug("Version gate: skipping sensor %s (min_ver=%s, modbus_version=%s)",
                          s.get("id", "?"), s.get("min_modbus_version"), modbus_version)
            continue
        sensor_id = s.get("id")
        if "address" not in s:
            _LOGGER.warning("Skipping sensor without address: %s", s.get("id") or s.get("name", "?"))
            continue
        sensor_name = f"{sensor_id}_device" if sensor_id else s.get("name", "unknown")
        sensor = {
            "platform": "modbus_controller",
            "modbus_controller_id": _poll_controller(s, 0),
            "id": sensor_id,
            "name": sensor_name,
            "address": int(s["address"]),
            "register_type": s.get("register_type", "read").lower(),
            "value_type": s.get("value_type", "U_WORD"),
        }
        for key in ("unit", "device_class", "state_class", "icon", "entity_category"):
            yaml_key = "unit_of_measurement" if key == "unit" else key
            if s.get(key):
                sensor[yaml_key] = s[key]
        # [P1g] Propagate display precision so HA renders sub-unit values at the
        # intended resolution instead of the integer default. The MIC600 Iac1
        # current (scale 0.1) otherwise rounds 0.3 A → "0 A". `is not None` so an
        # explicit accuracy_decimals of 0 is honored too (0 is falsy).
        if s.get("accuracy_decimals") is not None:
            sensor["accuracy_decimals"] = s["accuracy_decimals"]
        _apply_disabled_by_default(sensor, s)
        scale = s.get("scale", 1)
        if scale != 1:
            sensor["filters"] = [{"multiply": scale}]
        config["sensor"].append(sensor)

    for n in numbers:
        if not isinstance(n, dict):
            continue
        if not _should_emit(n, tier):
            _LOGGER.debug("Tier gate: skipping number %s (tier=%s > effective=%s)",
                          n.get("id", "?"), _tier_of(n), tier)
            continue
        if not _version_ok(n, modbus_version):
            _LOGGER.debug("Version gate: skipping number %s (min_ver=%s, modbus_version=%s)",
                          n.get("id", "?"), n.get("min_modbus_version"), modbus_version)
            continue
        number_id = n.get("id")
        if "address" not in n:
            _LOGGER.warning("Skipping number without address: %s", number_id or n.get("name", "?"))
            continue
        number_name = f"{number_id}_device" if number_id else n.get("name", "unknown")
        number = {
            "platform": "modbus_controller",
            "modbus_controller_id": "inverter",
            "id": number_id,
            "name": number_name,
            "address": int(n["address"]),
            "register_type": n.get("register_type", "holding").lower(),
            "value_type": n.get("value_type", "U_WORD"),
        }
        for key in ("min_value", "max_value", "step"):
            if key in n:
                number[key] = n[key]
        for key in ("unit", "icon", "entity_category"):
            yaml_key = "unit_of_measurement" if key == "unit" else key
            if n.get(key):
                number[yaml_key] = n[key]
        _apply_disabled_by_default(number, n)
        scale = n.get("scale", 1)
        if scale != 1:
            number["multiply"] = scale
        # Guardrails for holding register writes: poll rarely (slow controller),
        # force separate Modbus command grouping, use FC16 (write multiple).
        if number["register_type"] == "holding":
            number.setdefault("use_write_multiple", n.get("use_write_multiple", True))
            number["modbus_controller_id"] = _poll_controller(n, 999)
            number.setdefault("reuse_previous_range", n.get("reuse_previous_range", False))
        config["number"].append(number)

    # Derived watt sensors (from percent-of-nominal-power numbers)
    _emit_derived_watt_sensors(config, numbers, registry, tier, modbus_version)

    for sw in switches:
        if not isinstance(sw, dict):
            continue
        if not _should_emit(sw, tier):
            _LOGGER.debug("Tier gate: skipping switch %s (tier=%s > effective=%s)",
                          sw.get("id", "?"), _tier_of(sw), tier)
            continue
        if not _version_ok(sw, modbus_version):
            _LOGGER.debug("Version gate: skipping switch %s (min_ver=%s, modbus_version=%s)",
                          sw.get("id", "?"), sw.get("min_modbus_version"), modbus_version)
            continue
        switch_id = sw.get("id")
        if "address" not in sw:
            _LOGGER.warning("Skipping switch without address: %s", switch_id or sw.get("name", "?"))
            continue
        switch_name = f"{switch_id}_device" if switch_id else sw.get("name", "unknown")
        switch = {
            "platform": "modbus_controller",
            "modbus_controller_id": "inverter",
            "id": switch_id,
            "name": switch_name,
            "address": int(sw["address"]),
            "register_type": sw.get("register_type", "holding").lower(),
            "bitmask": 1,
        }
        if "on_value" in sw:
            switch["write_lambda"] = f"return {sw['on_value']};"
        for key in ("icon", "entity_category"):
            if sw.get(key):
                switch[key] = sw[key]
        _apply_disabled_by_default(switch, sw)
        # Guardrails for holding register writes (same as numbers).
        if switch["register_type"] == "holding":
            switch.setdefault("use_write_multiple", sw.get("use_write_multiple", True))
            switch["modbus_controller_id"] = _poll_controller(sw, 999)
            switch.setdefault("reuse_previous_range", sw.get("reuse_previous_range", False))
        config["switch"].append(switch)

    # EPIC-012 / TASK-014Q: Emit registry-defined selects.
    # ``modbus_controller`` select expects an ``optionsmap`` keyed by label
    # with the raw integer value as the value. The registry stores the
    # inverse direction (raw → label), so we invert it here.
    # Tier, version, and ``generator_skip`` gates apply identically to
    # other entity buckets. Unsafe selects are blocked in extended; entries
    # with ``generator_skip: true`` (e.g. work_mode HR1080 address conflict)
    # are blocked even in unsafe builds.
    for sel in selects:
        if not isinstance(sel, dict):
            continue
        if not _should_emit(sel, tier):
            _LOGGER.debug(
                "Tier gate: skipping select %s (tier=%s > effective=%s)",
                sel.get("id", "?"), _tier_of(sel), tier,
            )
            continue
        if not _version_ok(sel, modbus_version):
            _LOGGER.debug(
                "Version gate: skipping select %s (min_ver=%s, modbus_version=%s)",
                sel.get("id", "?"), sel.get("min_modbus_version"), modbus_version,
            )
            continue
        select_id = sel.get("id")
        if "address" not in sel:
            _LOGGER.warning(
                "Skipping select without address: %s",
                select_id or sel.get("name", "?"),
            )
            continue
        options = sel.get("options")
        if not isinstance(options, dict) or not options:
            _LOGGER.warning(
                "Skipping select without options map: %s",
                select_id or sel.get("name", "?"),
            )
            continue
        # Registry stores raw_value(str) → label; ESPHome optionsmap is label → raw_value(int).
        try:
            optionsmap = {label: int(raw) for raw, label in options.items()}
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Skipping select with non-integer option keys: %s",
                select_id or sel.get("name", "?"),
            )
            continue
        select_name = f"{select_id}_device" if select_id else sel.get("name", "unknown")
        # TASK-20260522: `register_type` is NOT a valid option for
        # `select.modbus_controller` (ESPHome 2025.12.0 rejects it —
        # select implies a holding-register read/write). Keep the registry's
        # register_type as an internal-only value to drive the holding-write
        # guardrails, but never emit it into the generated YAML. All current
        # SPH10K selects are register_type=holding, so write semantics are
        # unchanged by this fix.
        reg_type = sel.get("register_type", "holding").lower()
        select_entry = {
            "platform": "modbus_controller",
            "modbus_controller_id": "inverter",
            "id": select_id,
            "name": select_name,
            "address": int(sel["address"]),
            "value_type": sel.get("value_type", "U_WORD"),
            "optionsmap": optionsmap,
        }
        for key in ("icon", "entity_category"):
            if sel.get(key):
                select_entry[key] = sel[key]
        _apply_disabled_by_default(select_entry, sel)
        # Guardrails for holding register writes (same as numbers/switches).
        if reg_type == "holding":
            select_entry.setdefault("use_write_multiple", sel.get("use_write_multiple", True))
            select_entry["modbus_controller_id"] = _poll_controller(sel, 999)
            select_entry.setdefault("reuse_previous_range", sel.get("reuse_previous_range", False))
        config["select"].append(select_entry)


# Buckets that can carry a read-back opt-in, as (generated-config key, registry key).
_READBACK_BUCKETS: tuple[tuple[str, str], ...] = (
    ("number", "numbers"),
    ("switch", "switches"),
    ("select", "selects"),
)

# Re-read delays after a write, in milliseconds. The first lands after the
# inverter has had time to apply the value, the second survives one retry of
# the write command.
_READBACK_DELAYS_MS: tuple[int, ...] = (700, 2500)


def _readback_lambda_block(address: int, entity_id: str, timer_address: int) -> str:
    """C++ for one control: read back twice after a write to ``address``.

    The ``function_code`` filter admits only FC16/FC06 (writes). The re-read is
    sent by a ``modbus_client`` action, which never fires the controllers'
    ``on_command_sent``, so it cannot re-trigger this hook.
    The timeouts are *named* after ``timer_address``, so a retry of the same
    write re-arms the pending re-read instead of stacking a second one. The
    two addresses of a ``block_on`` block that start its read share the names.
    ``id(inverter)`` is passed as-is, never ``&id(inverter)``: ESPHome's
    lambda rewriting (``cpp_generator.py`` ``process_lambda``) replaces a bare
    ``id(x)`` for a component with the pointer variable ``x`` itself, so
    ``&id(x)`` is a pointer-to-pointer and does not compile.
    """
    return (
        f"if ((function_code == 16 || function_code == 6) && address == {address}) {{\n"
        f"  auto rb = []() {{ id(readback_{entity_id}).execute(); }};\n"
        f"  App.scheduler.set_timeout(id(inverter), \"rb1_{timer_address}\", {_READBACK_DELAYS_MS[0]}, rb);\n"
        f"  App.scheduler.set_timeout(id(inverter), \"rb2_{timer_address}\", {_READBACK_DELAYS_MS[1]}, rb);\n"
        f"}}\n"
    )


def _readback_script(address: int, entity_id: str, controller: dict) -> dict:
    """The ``script`` that reads one register back and publishes the answer.

    ``modbus_client.read_holding_registers`` goes to the same hub and device
    address as the controllers. It hands over register words, and
    ``parse_and_publish`` takes the bytes as they came over the wire (high byte
    first). It only delivers a successful answer of the requested length.

    It does not repeat an unanswered read. The ``modbus`` hub logs a warning
    for an unanswered request and for an error answer, without the register.
    """
    publish = (
        "const uint8_t data[2] = {static_cast<uint8_t>(values[0] >> 8), "
        "static_cast<uint8_t>(values[0] & 0xFF)};\n"
        f"id({entity_id}).parse_and_publish(data);"
    )
    return {
        "id": f"readback_{entity_id}",
        "then": [{
            "modbus_client.read_holding_registers": {
                "modbus_id": controller["modbus_id"],
                "address": controller["address"],
                "start_address": address,
                "count": 1,
                "on_response": {"then": [{"lambda": _LiteralStr(publish)}]},
            }
        }],
    }


def _readback_block_script(
    address: int, switch_id: str, entity_ids: list[str], controller: dict,
) -> dict:
    """The ``script`` that reads a ``block_on`` block back in one request.

    One read of all its registers, from ``address`` on; each word goes to the
    entity at that position, as in :func:`_readback_script`. After the block
    ESPHome names only its start address to ``on_command_sent``, so without
    this the switch would show on until the next poll even if the inverter
    refused the block (S13 B11-3: exception 4, enable stayed 0). It also runs
    after a write of the switch's register alone, which can change the block's
    other registers on the inverter (T1-C).
    """
    publish = "\n".join(
        f"const uint8_t d{i}[2] = {{static_cast<uint8_t>(values[{i}] >> 8), "
        f"static_cast<uint8_t>(values[{i}] & 0xFF)}};\n"
        f"id({entity_id}).parse_and_publish(d{i});"
        for i, entity_id in enumerate(entity_ids)
    )
    return {
        "id": f"readback_block_{switch_id}",
        "then": [{
            "modbus_client.read_holding_registers": {
                "modbus_id": controller["modbus_id"],
                "address": controller["address"],
                "start_address": address,
                "count": len(entity_ids),
                "on_response": {"then": [{"lambda": _LiteralStr(publish)}]},
            }
        }],
    }


def _readback_blocks(
    config: dict, regs: dict, hooked: list[tuple[int, str]],
) -> list[tuple[str, list[tuple[int, str]]]]:
    """``(switch id, [(address, id), ...])`` of every emitted ``block_on``.

    The members are the named numbers and the switch itself, in address order.
    Each of them must have opted in to the read-back, so the block read can
    publish to it (``reuse_previous_range: false`` is checked with the opt-in).
    """
    def by_id(cfg_key: str) -> dict[str, dict]:
        bucket = config.get(cfg_key)
        return {
            e["id"]: e for e in (bucket if isinstance(bucket, list) else [])
            if isinstance(e, dict) and e.get("id")
        }

    switches, numbers = by_id("switch"), by_id("number")
    hooked_ids = {entity_id for _address, entity_id in hooked}
    raw_entries = regs.get("switches")
    blocks: list[tuple[str, list[tuple[int, str]]]] = []
    for entry in raw_entries if isinstance(raw_entries, list) else []:
        if not isinstance(entry, dict):
            continue
        seq = entry.get("write_sequence")
        if not isinstance(seq, dict) or "block_on" not in seq:
            continue
        switch = switches.get(entry.get("id"))
        if switch is None:
            continue
        own_id, own_address = str(entry["id"]), int(switch["address"])
        where = f"write_sequence of '{own_id}'"
        members = _block_on_members(
            own_id, own_address, seq["block_on"], numbers, where
        ) + [(own_address, own_id)]
        for _address, ref in members:
            if ref not in hooked_ids:
                raise YamlGenerationError(
                    f"{where}: block_on needs readback_after_write on '{ref}'"
                )
        blocks.append((own_id, members))
    starts = [members[0][0] for _own, members in blocks]
    if len(set(starts)) != len(starts):
        raise YamlGenerationError("two block_on blocks start at the same address")
    return blocks


def _add_readback_transactions(config: dict, registry: dict) -> None:
    """Emit ``on_command_sent`` re-reads for controls opting in (PD-17/C2).

    ESPHome's ``modbus_number`` publishes the value it just wrote without ever
    confirming it (``modbus_number.cpp:88``, ESPHome 2026.8.1). Combined with
    rare polls, a control therefore displays its own last write until the next
    poll: up to about five minutes on the slow controller, hours with the former
    ``skip_updates`` guardrail — which is how a write that never took effect
    looked like a success, and how the counter-check in #299 became impossible.

    A registry entry with ``readback_after_write: true`` gets a hook that
    re-reads its register (FC03) twice after every write and republishes the
    device's answer, so the entity shows what the inverter holds. The hook
    starts a ``script`` that does the read (:func:`_readback_script`).

    Runs *after* :func:`_add_registers`, so the tier, version and
    ``generator_skip`` gates have already decided what exists: this function
    only ever hooks entities that were actually emitted.
    """
    regs = registry.get("registers")
    if not isinstance(regs, dict):
        return

    hooked: list[tuple[int, str]] = []
    for cfg_key, reg_key in _READBACK_BUCKETS:
        emitted = config.get(cfg_key)
        if not isinstance(emitted, list):
            continue
        by_id = {
            e.get("id"): e
            for e in emitted
            if isinstance(e, dict) and e.get("id")
        }
        raw_entries = regs.get(reg_key)
        entries = raw_entries if isinstance(raw_entries, list) else []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("readback_after_write"):
                continue
            entity_id = entry.get("id")
            emitted_entry = by_id.get(entity_id)
            if emitted_entry is None:
                # Gated out by tier/version/generator_skip — nothing to hook.
                _LOGGER.debug(
                    "Read-back: %s opted in but was not emitted — skipping", entity_id
                )
                continue
            # Selects never carry register_type in the generated YAML (it implies
            # holding); fall back to the registry's own value for them.
            reg_type = emitted_entry.get(
                "register_type", entry.get("register_type", "holding")
            )
            if str(reg_type).lower() != "holding":
                raise YamlGenerationError(
                    f"readback_after_write is only valid on holding registers, "
                    f"but '{entity_id}' is register_type '{reg_type}'"
                )
            # The re-read asks for exactly (address, 1). Unless
            # reuse_previous_range is false, the entity may join the range of
            # the entity before it, and the single-register answer would not
            # map back onto it. Fail closed.
            if emitted_entry.get("reuse_previous_range") is not False:
                raise YamlGenerationError(
                    f"readback_after_write requires reuse_previous_range: false, "
                    f"but '{entity_id}' has "
                    f"reuse_previous_range={emitted_entry.get('reuse_previous_range')!r}"
                )
            hooked.append((int(emitted_entry["address"]), str(entity_id)))

    blocks = _readback_blocks(config, regs, hooked)
    if not hooked:
        # No opt-in entity emitted — leave the controller block untouched.
        return

    # If the declared floor ever drops below the version this code was compiled
    # with, generation stops here rather than shipping YAML that may not build
    # on the version we told the user to install.
    if _version_tuple(ESPHOME_MIN_VERSION) < _version_tuple(READBACK_MIN_ESPHOME):
        raise YamlGenerationError(
            f"read-back needs ESPHome >= {READBACK_MIN_ESPHOME}, but the "
            f"declared floor is {ESPHOME_MIN_VERSION}"
        )

    controllers = config.get("modbus_controller")
    if not (isinstance(controllers, list) and controllers
            and isinstance(controllers[0], dict)):
        raise YamlGenerationError(
            "readback_after_write requested but no modbus_controller to attach it to"
        )
    if not {"modbus_id", "address"} <= set(controllers[0]):
        raise YamlGenerationError(
            "readback_after_write needs modbus_id and address on the modbus_controller"
        )
    scripts = config.get("script")
    if scripts is None:
        scripts = []
    if not isinstance(scripts, list):
        raise YamlGenerationError("readback_after_write needs 'script' to be a list")
    # A write that starts at a block's first address reads the whole block back
    # in one request, also when only that first number was written: it costs
    # no extra request and also covers the block that the switch and a select
    # send. A write of the switch's register alone reads the block too: the
    # SPH10K then puts the start and stop it was last given into that window
    # (Bench 05, 2026-12-14). Those two addresses get no single read.
    block_of = {
        address: (members[0][0], own_id)
        for own_id, members in blocks
        for address in (members[0][0], members[-1][0])
    }
    new_scripts = [
        _readback_script(address, entity_id, controllers[0])
        for address, entity_id in hooked
        if address not in block_of
    ] + [
        _readback_block_script(
            members[0][0], own_id, [ref for _a, ref in members], controllers[0]
        )
        for own_id, members in blocks
    ]
    # ESPHome refuses an id given twice ("ID ... redefined"). The block script
    # of a switch and the single script of an entity named block_<switch> would
    # both be readback_block_<switch> (Codex B1 on #416). So each new script id
    # must be free among the new scripts and the entries of the top-level lists.
    taken = [
        str(e["id"]) for value in config.values() if isinstance(value, list)
        for e in value if isinstance(e, dict) and "id" in e
    ] + [script["id"] for script in new_scripts]
    for script in new_scripts:
        if taken.count(script["id"]) > 1:
            raise YamlGenerationError(
                f"read-back script id '{script['id']}' is used more than once"
            )
    config["script"] = scripts + new_scripts
    routes = []
    for address, entity_id in hooked:
        if address in block_of:
            start, own_id = block_of[address]
            routes.append((address, f"block_{own_id}", start))
        else:
            routes.append((address, entity_id, address))
    # rstrip: a body without a trailing newline renders as ``|-`` (strip
    # chomping), which is the conventional ESPHome lambda form.
    # A write fires the hook of the controller that sent it: the controller of
    # the control whose command it was, also for the other registers its
    # write_sequence writes. So every controller carries all blocks; the named
    # timers live on ``inverter`` in each of them, so a second trigger re-arms
    # instead of stacking.
    body = "".join(
        _readback_lambda_block(address, entity_id, timer_address)
        for address, entity_id, timer_address in routes
    ).rstrip("\n")
    for controller in controllers:
        controller["on_command_sent"] = {"then": [{"lambda": _LiteralStr(body)}]}
    _LOGGER.info("Read-back hooks emitted for %d control(s)", len(hooked))


# Buckets that can carry ``write_sequence``, as (generated-config key, registry key).
_WRITE_SEQUENCE_BUCKETS: tuple[tuple[str, str], ...] = (
    ("number", "numbers"),
    ("switch", "switches"),
    ("select", "selects"),
)

_WRITE_SEQUENCE_KEYS = frozenset({"before", "after", "refuse_on", "block_on"})
_WRITE_STEP_KEYS = frozenset({
    "address", "value", "value_by_option", "value_from",
    "only_when_written", "only_when_select", "zero_unless_differs",
})
_WRITE_VALUE_KEYS = ("value", "value_by_option", "value_from")


def _is_u16(value: Any) -> bool:
    """A raw register value: an int (never a bool) in 0..65535."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 65535


# Value types that ESPHome writes as one register (``number_to_payload``,
# ``modbus_helpers.h:359-374``, ESPHome 2026.8.1). The lambda's own commands
# always write one register, so a number or select it writes, and a number it
# reads, must be one of these.
_ONE_REGISTER_VALUE_TYPES = frozenset({"U_WORD", "S_WORD"})


def _is_one_register(emitted_entry: dict) -> bool:
    """True if ESPHome writes this number's value as one register."""
    value_type = emitted_entry.get("value_type", "U_WORD")
    return isinstance(value_type, str) and value_type in _ONE_REGISTER_VALUE_TYPES


def _shown(value: Any) -> str:
    """A registry value as it may appear in an error message.

    Only short ints and strings are echoed; any other value is named by its
    type, so a message never carries a whole dict or list.
    """
    text = repr(value)
    if isinstance(value, (int, str)) and len(text) <= 40:
        return text
    return f"<{type(value).__name__}>"


def _write_command(address: int, value_expr: str) -> str:
    """C++ that queues one FC16 write of ``value_expr`` to ``address``.

    The helper ESPHome uses for its own write with ``use_write_multiple``
    (``modbus_number.cpp``, ``modbus_switch.cpp``, ``modbus_select.cpp``,
    2026.11.1), called on the entity (``item``), so the command goes through
    the entity's own controller. Once a lambda has called it, ESPHome does not
    write the entity's own register any more.

    Before every new command ESPHome drops the entity's earlier writes, also
    when the lambda then refuses the new one (``clear_tx_queue_for_device``).
    One not sent yet is not sent. One already sent and not answered yet is
    detached from the entity: it is not repeated and does not count towards
    the offline detection. The ``modbus`` hub still logs a missing answer or
    an error answer, without the register.
    """
    return _write_block_command(address, [value_expr])


def _write_block_command(address: int, value_exprs: list[str]) -> str:
    """C++ that queues one FC16 write of ``value_exprs`` from ``address`` on.

    The same helper as :func:`_write_command`, with one register per value.
    ESPHome sends such a block as one FC16 request. Whether an inverter that
    refuses the block may still have written part of it was not measured.
    """
    return (
        f"item->write_multiple_registers({address}, "
        f"std::array<uint16_t, {len(value_exprs)}>{{{', '.join(value_exprs)}}});"
    )


def _times_known(members: list[tuple[int, str]]) -> str:
    """C++ condition: every number of a block has a value."""
    return " && ".join(
        f"id({ref}).has_state() && !std::isnan(id({ref}).state)" for _a, ref in members
    )


def _block_write(members: list[tuple[int, str]], last_expr: str) -> str:
    """C++ that queues one block: the numbers' values, then ``last_expr``.

    ``last_expr`` is the value of the switch's own register, which sits
    directly after the numbers.
    """
    values = [f"static_cast<uint16_t>(std::lround(id({ref}).state))" for _a, ref in members]
    return _write_block_command(members[0][0], values + [last_expr])


def _block_on_members(
    own_id: str, own_address: int, ids: Any, emitted_numbers: dict[str, dict], where: str,
) -> list[tuple[int, str]]:
    """``(address, id)`` of the numbers a switch's ``block_on`` names, in order.

    Turning such a switch on writes one block from the first number's address
    up to the switch's own address: the numbers' values, then 1 (B, E3 = C:
    the inverter took Battery First window 1 as the block HR1100-1102 while
    Grid First ran, but refused HR1102 = 1 alone; S13, 2026-12-05). Turning it
    off, and a select that writes the switch's register, send the same block
    while the numbers have values (T1-C: after HR1082 or HR1102 alone, the
    SPH10K puts the start and stop it was last given into that window). So the
    numbers must sit directly before the switch, in this order, each written
    as one register. Raises :class:`YamlGenerationError` otherwise.
    """
    if (not isinstance(ids, list) or not ids
            or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
        raise YamlGenerationError(f"{where}: block_on needs a non-empty list of different entity ids")
    members: list[tuple[int, str]] = []
    for offset, ref in enumerate(ids):
        if ref == own_id:
            raise YamlGenerationError(f"{where}: block_on refers to the entry itself")
        num = emitted_numbers.get(ref)
        if num is None:
            raise YamlGenerationError(
                f"{where}: block_on '{ref}' is no number in this firmware"
            )
        if "multiply" in num:
            raise YamlGenerationError(f"{where}: block_on '{ref}' needs scale 1")
        if not _is_one_register(num):
            raise YamlGenerationError(
                f"{where}: block_on '{ref}' needs value_type U_WORD or S_WORD"
            )
        address = int(num["address"])
        if address != own_address - len(ids) + offset:
            raise YamlGenerationError(
                f"{where}: block_on '{ref}' is at {address}; the numbers must sit "
                f"directly before the entry's own address {own_address}, in order"
            )
        members.append((address, ref))
    return members


def _write_sequence_lambda(
    cfg_key: str, entry: dict, emitted_entry: dict, emitted: dict[str, dict[str, dict]],
    block_switches: dict[int, tuple[str, Any]],
) -> str:
    """C++ body of the ``write_lambda`` for one emitted entry (A-2c GO-2b).

    ``emitted`` maps each generated-config key to ``{id: emitted entry}``: the
    entities that survived the tier, version and ``generator_skip`` gates.
    ``block_switches`` maps the address of each emitted switch with
    ``block_on`` to its id and its ``block_on``.
    Raises :class:`YamlGenerationError` for anything it cannot build exactly.
    """
    own_id = str(entry.get("id"))
    where = f"write_sequence of '{own_id}'"
    seq = entry.get("write_sequence")
    if not isinstance(seq, dict) or not seq or set(seq) - _WRITE_SEQUENCE_KEYS:
        raise YamlGenerationError(
            f"{where}: needs 'before', 'after', 'refuse_on' and/or 'block_on' and nothing else"
        )
    for phase in seq:
        if not isinstance(seq[phase], list) or not seq[phase]:
            raise YamlGenerationError(f"{where}: '{phase}' must be a non-empty list")
    if emitted_entry.get("use_write_multiple") is not True:
        raise YamlGenerationError(f"{where}: needs use_write_multiple: true")
    if "on_value" in entry or "off_value" in entry:
        raise YamlGenerationError(f"{where}: cannot be combined with on_value/off_value")
    if cfg_key == "number" and "multiply" in emitted_entry:
        raise YamlGenerationError(f"{where}: a number needs scale 1")
    if cfg_key == "number" and "after" in seq and not _is_one_register(emitted_entry):
        raise YamlGenerationError(
            f"{where}: a number with 'after' needs value_type U_WORD or S_WORD"
        )
    if cfg_key == "select" and "after" in seq:
        raise YamlGenerationError(f"{where}: a select takes only 'before'")
    if "refuse_on" in seq and cfg_key not in ("switch", "select"):
        raise YamlGenerationError(f"{where}: refuse_on needs a switch or a select")
    if "block_on" in seq and cfg_key != "switch":
        raise YamlGenerationError(f"{where}: block_on needs a switch")
    if "block_on" in seq and "before" in seq:
        raise YamlGenerationError(f"{where}: block_on cannot be combined with 'before'")
    own_address = int(emitted_entry["address"])
    block: list[tuple[int, str]] = []
    if "block_on" in seq:
        block = _block_on_members(
            own_id, own_address, seq["block_on"], emitted["number"], where
        )

    checks: list[str] = []
    checked: set[str] = set()
    switch_refs: list[str] = []
    step_addresses: set[int] = set()

    def ref_value(ref: Any, phase: str) -> str:
        if not isinstance(ref, str):
            raise YamlGenerationError(f"{where}: {phase} step: value_from needs an entity id")
        if ref == own_id:
            raise YamlGenerationError(f"{where}: {phase} step refers to the entry itself")
        if ref in emitted["number"]:
            if "multiply" in emitted["number"][ref]:
                raise YamlGenerationError(f"{where}: value_from '{ref}' needs scale 1")
            if not _is_one_register(emitted["number"][ref]):
                raise YamlGenerationError(
                    f"{where}: value_from '{ref}' needs value_type U_WORD or S_WORD"
                )
            if ref not in checked:
                checked.add(ref)
                checks.append(
                    f"if (!id({ref}).has_state() || std::isnan(id({ref}).state)) return {{}};"
                )
            return f"static_cast<uint16_t>(std::lround(id({ref}).state))"
        if ref in emitted["switch"]:
            # No has_state() guard: ESPHome 2026.8.2 Switch::publish_state never
            # sets the flag (switch.cpp:56-68), so a guard would always return.
            switch_refs.append(ref)
            return f"static_cast<uint16_t>(id({ref}).state ? 1 : 0)"
        raise YamlGenerationError(
            f"{where}: value_from '{ref}' is no number or switch in this firmware"
        )

    def select_index(cond: Any, where_step: str, field: str) -> tuple[str, int]:
        """The select an ``{id, raw}`` condition names and the index of its raw value."""
        if not isinstance(cond, dict) or set(cond) != {"id", "raw"}:
            raise YamlGenerationError(f"{where}: {where_step}: {field} needs id and raw")
        if not isinstance(cond["id"], str):
            raise YamlGenerationError(f"{where}: {where_step}: {field}.id needs an id")
        sel = emitted["select"].get(cond["id"])
        if sel is None:
            raise YamlGenerationError(
                f"{where}: {field} '{cond['id']}' is no select in this firmware"
            )
        raws = list(sel["optionsmap"].values())
        if not _is_u16(cond["raw"]) or cond["raw"] not in raws:
            raise YamlGenerationError(
                f"{where}: {field} raw {_shown(cond['raw'])} is no option of '{cond['id']}'"
            )
        return cond["id"], raws.index(cond["raw"])

    def select_condition(cond: Any, phase: str) -> str:
        sel_id, index = select_index(cond, f"{phase} step", "only_when_select")
        return (
            f"id({sel_id}).active_index().has_value() && "
            f"*id({sel_id}).active_index() == {index}"
        )

    def differs_condition(ids: Any, where_step: str, field: str) -> str:
        """C++ condition: both numbers have a value and the values differ.

        The entry's own number stands for ``x``, the value being written.
        """
        if (not isinstance(ids, list) or len(ids) != 2
                or not all(isinstance(i, str) for i in ids) or ids[0] == ids[1]):
            raise YamlGenerationError(
                f"{where}: {where_step}: {field} needs two different entity ids"
            )
        known: list[str] = []
        operands: list[str] = []
        for ref in ids:
            if ref == own_id:
                if cfg_key != "number" or field != "zero_unless_differs":
                    raise YamlGenerationError(
                        f"{where}: {where_step}: {field} refers to the entry itself"
                    )
                if not _is_one_register(emitted_entry):
                    raise YamlGenerationError(
                        f"{where}: {field} '{ref}' needs value_type U_WORD or S_WORD"
                    )
                operands.append("std::lround(x)")
                continue
            num = emitted["number"].get(ref)
            if num is None:
                raise YamlGenerationError(
                    f"{where}: {field} '{ref}' is no number in this firmware"
                )
            if "multiply" in num:
                raise YamlGenerationError(f"{where}: {field} '{ref}' needs scale 1")
            if not _is_one_register(num):
                raise YamlGenerationError(
                    f"{where}: {field} '{ref}' needs value_type U_WORD or S_WORD"
                )
            known.append(f"id({ref}).has_state() && !std::isnan(id({ref}).state)")
            operands.append(f"std::lround(id({ref}).state)")
        return " && ".join(known + [f"{operands[0]} != {operands[1]}"])

    def refuse_lines() -> list[str]:
        lines: list[str] = []
        for rule in seq.get("refuse_on", []):
            if cfg_key == "select":
                # A select refuses one of its own options (A-2c E17 Teil 4).
                if not isinstance(rule, dict) or set(rule) != {"option", "unless_differs"}:
                    raise YamlGenerationError(
                        f"{where}: refuse_on rule in a select needs option and unless_differs"
                    )
                raws = list(emitted_entry["optionsmap"].values())
                if not _is_u16(rule["option"]) or rule["option"] not in raws:
                    raise YamlGenerationError(
                        f"{where}: refuse_on option {_shown(rule['option'])} "
                        f"is no option of '{own_id}'"
                    )
                cond = differs_condition(rule["unless_differs"], "refuse_on", "unless_differs")
                lines.append(f"if (value == {rule['option']} && !({cond})) return {{}};")
                continue
            if not isinstance(rule, dict) or len(rule) != 1 or not (
                    set(rule) <= {"when_select", "unless_differs"}):
                raise YamlGenerationError(
                    f"{where}: refuse_on rule needs exactly one of when_select, unless_differs"
                )
            if "when_select" in rule:
                sel_id, index = select_index(rule["when_select"], "refuse_on", "when_select")
                lines.append(
                    f"if (x && (!id({sel_id}).active_index().has_value() || "
                    f"*id({sel_id}).active_index() == {index})) return {{}};"
                )
            else:
                cond = differs_condition(rule["unless_differs"], "refuse_on", "unless_differs")
                lines.append(f"if (x && !({cond})) return {{}};")
        return lines

    def block_of_step(address: int, phase: str) -> list[tuple[int, str]]:
        """The block a select's ``before`` step writes instead of one register.

        Empty unless the step writes the register of an emitted switch with
        ``block_on``.
        """
        if cfg_key != "select" or phase != "before" or address not in block_switches:
            return []
        switch_id, ids = block_switches[address]
        members = _block_on_members(switch_id, address, ids, emitted["number"], where)
        others = {s.get("address") for s in seq[phase] if isinstance(s, dict)}
        for member, _ref in members:
            if member in others:
                raise YamlGenerationError(
                    f"{where}: {phase} step address {member} is part of the block of '{switch_id}'"
                )
        return members

    def step_lines(phase: str) -> list[str]:
        lines: list[str] = []
        for step in seq.get(phase, []):
            if not isinstance(step, dict) or set(step) - _WRITE_STEP_KEYS:
                raise YamlGenerationError(f"{where}: {phase} step has an unknown key")
            sources = [k for k in _WRITE_VALUE_KEYS if k in step]
            if len(sources) != 1:
                raise YamlGenerationError(
                    f"{where}: {phase} step needs exactly one of value, value_by_option, value_from"
                )
            address = step.get("address")
            if not _is_u16(address) or address == own_address:
                raise YamlGenerationError(
                    f"{where}: {phase} step address {_shown(address)} is invalid or the entry's own"
                )
            if any(address == member for member, _ref in block):
                raise YamlGenerationError(
                    f"{where}: {phase} step address {address} is part of block_on"
                )
            # The hub refuses a second identical write of the same entity while
            # the first is open, so a step would be lost without notice.
            if address in step_addresses:
                raise YamlGenerationError(
                    f"{where}: {phase} step address {address} is already written by another step"
                )
            step_addresses.add(address)
            conds: list[str] = []
            if "only_when_written" in step:
                written = step["only_when_written"]
                if cfg_key != "switch" or not isinstance(written, bool):
                    raise YamlGenerationError(
                        f"{where}: only_when_written needs a switch and true or false"
                    )
                conds.append("x" if written else "!x")
            if "only_when_select" in step:
                conds.append(select_condition(step["only_when_select"], phase))
            zero_cond = None
            if "zero_unless_differs" in step:
                zero_cond = differs_condition(
                    step["zero_unless_differs"], f"{phase} step", "zero_unless_differs"
                )

            def gated(value_expr: str) -> str:
                if zero_cond is None or value_expr == "0":
                    return value_expr
                return f"static_cast<uint16_t>(({zero_cond}) ? {value_expr} : 0)"

            members = block_of_step(address, phase)

            def command_lines(when: list[str], value_expr: str) -> list[str]:
                """The step's write under ``when``; as a block while its times are known."""
                single = _write_command(address, value_expr)
                if not members:
                    return [f"if ({' && '.join(when)}) {single}" if when else single]
                other = f"else if ({' && '.join(when)}) " if when else "else "
                return [
                    f"if ({' && '.join(when + [_times_known(members)])}) "
                    f"{_block_write(members, value_expr)}",
                    other + single,
                ]

            if sources[0] == "value_by_option":
                mapping = step["value_by_option"]
                if cfg_key != "select":
                    raise YamlGenerationError(f"{where}: value_by_option needs a select")
                raws = list(emitted_entry["optionsmap"].values())
                if (not isinstance(mapping, dict)
                        or set(mapping) != {str(r) for r in raws}
                        or not all(_is_u16(v) for v in mapping.values())):
                    raise YamlGenerationError(
                        f"{where}: value_by_option must give one raw value for each option"
                    )
                for raw in raws:
                    lines.extend(command_lines(
                        [f"value == {raw}"] + conds, gated(str(mapping[str(raw)]))
                    ))
                continue
            if sources[0] == "value":
                if not _is_u16(step["value"]):
                    raise YamlGenerationError(f"{where}: {phase} step value {_shown(step['value'])} is no raw value")
                expr = str(step["value"])
            else:
                expr = ref_value(step["value_from"], phase)
            lines.extend(command_lines(conds, gated(expr)))
        return lines

    refuse = refuse_lines()
    before = step_lines("before")
    after = step_lines("after")
    if switch_refs and not checked:
        # The guard of a number covers the first read after the start. A switch
        # has none (see ref_value), so a sequence needs a number reference too.
        raise YamlGenerationError(
            f"{where}: value_from '{switch_refs[0]}' is a switch and the sequence "
            "refers to no number; a switch has no read check, so it needs a number too"
        )
    if not before and not after and not block:
        # Only refuse_on: ESPHome writes the entity's own register itself.
        passed_on = "return value;" if cfg_key == "select" else "return x;"
        return "\n".join(refuse + checks + [passed_on])
    # With 'before' only, ESPHome would publish the new value of a number or
    # switch even if the hub did not take the writes: its own write publishes
    # only if taken, a lambda that has written publishes always. block_on cannot
    # stand next to 'before', so a switch with block_on needs no 'after' (Codex
    # B2 on #416); its read-back shows what the inverter holds.
    if cfg_key != "select" and before and not after:
        raise YamlGenerationError(f"{where}: a {cfg_key} with 'before' needs 'after' too")
    # A lambda that writes has to write the entity's own register too (see
    # _write_command), so that register must be one ESPHome would write as one.
    # A number gets here only with 'after', which is checked above.
    if cfg_key == "select" and not _is_one_register(emitted_entry):
        raise YamlGenerationError(
            f"{where}: a select with write steps needs value_type U_WORD or S_WORD"
        )
    own_expr = {
        "number": "static_cast<uint16_t>(std::lround(x))",
        "switch": "static_cast<uint16_t>(x ? 1 : 0)",
        "select": "static_cast<uint16_t>(value)",
    }[cfg_key]
    own_write = [_write_command(own_address, own_expr)]
    if block:
        # On and off write the block, so the window keeps its own times
        # (operator 2026-12-14). Off does not depend on them: without a value
        # for each number it writes the own register alone. On needs them.
        unknown = " || ".join(
            f"!id({ref}).has_state() || std::isnan(id({ref}).state)" for _a, ref in block
        )
        checks = checks + [f"if (x && ({unknown})) return {{}};"]
        own_write = [
            f"if (x) {_block_write(block, '1')}",
            f"else if ({_times_known(block)}) {_block_write(block, '0')}",
            f"else {own_write[0]}",
        ]
    # No publish_state: ESPHome publishes a number and a switch itself after
    # such a lambda; a select shows its value with the next read.
    return "\n".join(
        refuse + checks + before + own_write + after + ["return {};"]
    )


def _add_write_sequences(config: dict, registry: dict) -> None:
    """Give each emitted control with ``write_sequence`` its ``write_lambda``.

    Runs after :func:`_add_registers`, like the read-back step, so it sees only
    what the tier, version and ``generator_skip`` gates emitted. An entry that
    was not emitted gets nothing. An emitted entry whose sequence refers to an
    entity that was not emitted stops generation (Codex F1 on #385).
    """
    regs = registry.get("registers")
    if not isinstance(regs, dict):
        return
    emitted: dict[str, dict[str, dict]] = {}
    for cfg_key, _reg_key in _WRITE_SEQUENCE_BUCKETS:
        bucket = config.get(cfg_key)
        emitted[cfg_key] = {
            e["id"]: e for e in (bucket if isinstance(bucket, list) else [])
            if isinstance(e, dict) and e.get("id")
        }
    raw_switches = regs.get("switches")
    block_switches: dict[int, tuple[str, Any]] = {}
    for entry in raw_switches if isinstance(raw_switches, list) else []:
        if not isinstance(entry, dict):
            continue
        seq = entry.get("write_sequence")
        switch = emitted["switch"].get(entry.get("id"))
        if isinstance(seq, dict) and "block_on" in seq and switch is not None:
            block_switches[int(switch["address"])] = (str(entry["id"]), seq["block_on"])
    for cfg_key, reg_key in _WRITE_SEQUENCE_BUCKETS:
        raw_entries = regs.get(reg_key)
        for entry in raw_entries if isinstance(raw_entries, list) else []:
            if not isinstance(entry, dict) or "write_sequence" not in entry:
                continue
            emitted_entry = emitted[cfg_key].get(entry.get("id"))
            if emitted_entry is None:
                continue
            emitted_entry["write_lambda"] = _LiteralStr(
                _write_sequence_lambda(
                    cfg_key, entry, emitted_entry, emitted, block_switches
                )
            )


def _emit_derived_watt_sensors(
    config: dict,
    numbers: list,
    registry: dict,
    tier: str,
    modbus_version: int | None,
) -> None:
    """Emit template sensors for number entities with derived_watt_sensor config.

    Uses nominal_ac_power_w from the registry header to compute:
        watt = rate_percent * nominal_ac_power_w / 100.0

    Fail-closed: raises YamlGenerationError if nominal_ac_power_w is missing
    when a derived watt sensor is requested.
    """
    for n in numbers:
        if not isinstance(n, dict):
            continue
        dws = n.get("derived_watt_sensor")
        if not dws or not isinstance(dws, dict):
            continue
        # Only emit if the source number passes tier + version gates
        if not _should_emit(n, tier):
            continue
        if not _version_ok(n, modbus_version):
            continue

        source_id = n.get("id")
        if not source_id:
            continue

        nominal_w = registry.get("nominal_ac_power_w")
        if not nominal_w or not isinstance(nominal_w, (int, float)) or nominal_w <= 0:
            raise YamlGenerationError(
                f"nominal_ac_power_w is missing or invalid in registry header "
                f"(required for derived watt sensor from '{source_id}'). "
                f"Add nominal_ac_power_w to the registry JSON."
            )

        sensor_id = dws["id"]
        sensor_name = f"{sensor_id}_device"
        lambda_code = (
            f"if (id({source_id}).has_state()) "
            f"return id({source_id}).state * {float(nominal_w)} / 100.0; "
            f"return NAN;"
        )

        sensor = {
            "platform": "template",
            "id": sensor_id,
            "name": sensor_name,
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "entity_category": "diagnostic",
            "update_interval": "10s",
            "lambda": lambda_code,
        }
        if dws.get("icon"):
            sensor["icon"] = dws["icon"]

        config["sensor"].append(sensor)
        _LOGGER.info(
            "Derived watt sensor emitted: %s (source=%s, nominal=%dW)",
            sensor_id, source_id, nominal_w,
        )


def _apply_disabled_by_default(node: dict, reg: dict) -> None:
    """Map registry enabled_by_default / disabled_by_default → ESPHome disabled_by_default.

    Rules:
    - disabled_by_default present in reg → wins (explicit override)
    - enabled_by_default: false → emit disabled_by_default: true
    - enabled_by_default: true (or absent) → omit key (keep YAML clean)
    """
    if "disabled_by_default" in reg:
        node["disabled_by_default"] = bool(reg["disabled_by_default"])
    elif "enabled_by_default" in reg:
        if not bool(reg["enabled_by_default"]):
            node["disabled_by_default"] = True
        # enabled_by_default: true → omit


def _patch_secret_tokens(yaml_text: str) -> str:
    """Convert __SECRET_xxx__ → !secret xxx in rendered YAML."""
    return re.sub(
        r'(?m)^(\s*[\w\-]+:\s*)["\']?__SECRET_([A-Za-z0-9_\-]+)__["\']?\s*$',
        r"\1!secret \2",
        yaml_text,
    )


def derive_required_entity_names(
    registry_file: str,
    selected_tier: str = TIER_STANDARD,
    registry_root: Path | None = None,
) -> list[str] | None:
    """Return generated entity names required for adopt-time surface validation.

    Returns the ``name`` values (e.g. ``battery_soc_device``) that the
    generator would emit for each entity that passes the tier gate and is
    enabled by default.  HA stores this value as
    ``RegistryEntry.original_name`` after the ESPHome integration adopts
    the device.

    Rules (mirror ``_should_emit`` + ``_apply_disabled_by_default``):
    - Only entities whose tier rank <= ``selected_tier`` rank are included.
    - Entities with ``enabled_by_default: false`` (or ``disabled_by_default:
      true``) are excluded — they must not block adoption.
    - Entities with ``generator_skip: true`` are excluded.
    - Only ``sensors`` and ``numbers`` buckets are checked (the primary
      runtime surface for standard-tier adopt validation).

    Returns:
        ``list[str]`` (possibly empty) when the registry loaded successfully.
        ``None`` when the registry could not be loaded — callers must treat
        this as a hard failure, not a pass.  A ``None`` result means the
        contract cannot be derived, so adoption must not proceed silently.
    """
    try:
        registry = _load_registry(registry_file, registry_root)
    except Exception:
        _LOGGER.warning(
            "derive_required_entity_names: could not load registry %s — "
            "returning None (callers must fail-closed)",
            registry_file,
        )
        return None

    selected_rank = TIER_ORDER.get(selected_tier, 0)
    regs = registry.get("registers") or {}
    required: list[str] = []

    def _emit_candidate(reg: dict) -> bool:
        if not isinstance(reg, dict):
            return False
        if reg.get("generator_skip", False):
            return False
        entity_tier = reg.get("tier", TIER_STANDARD)
        entity_rank = TIER_ORDER.get(entity_tier, 0)
        if entity_rank > selected_rank:
            return False
        # Mirror _apply_disabled_by_default: disabled_by_default wins over
        # enabled_by_default when both are present.
        if reg.get("disabled_by_default", False):
            return False
        if not reg.get("enabled_by_default", True):
            return False
        return True

    for sensor in regs.get("sensors") or []:
        if not _emit_candidate(sensor):
            continue
        entity_id = sensor.get("id")
        if entity_id:
            required.append(f"{entity_id}_device")

    for number in regs.get("numbers") or []:
        if not _emit_candidate(number):
            continue
        entity_id = number.get("id")
        if entity_id:
            required.append(f"{entity_id}_device")

    return required
