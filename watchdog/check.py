from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

DEFAULT_BOX_MAX_AGE_S = 15 * 60
DEFAULT_SERVICE_MAX_AGE_S = 600


@dataclass(frozen=True)
class Transition:
    target: str
    status: Literal["down", "recovered"]
    message: str


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_age(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 120:
        return f"{total}s"
    minutes = total // 60
    if minutes < 120:
        return f"{minutes}m"
    hours = minutes // 60
    rem_min = minutes % 60
    return f"{hours}h {rem_min}m" if rem_min else f"{hours}h"


def _service_threshold(
    name: str,
    services_config: dict[str, Any],
    default: int,
) -> int:
    entry = services_config.get(name)
    if isinstance(entry, dict):
        val = entry.get("heartbeat_max_age_s")
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    elif isinstance(entry, int) and not isinstance(entry, bool) and entry > 0:
        return entry
    return default


def evaluate(
    beat: dict[str, Any] | None,
    prev_state: dict[str, Any],
    services_config: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    box_max_age_s: int = DEFAULT_BOX_MAX_AGE_S,
    default_service_max_age_s: int = DEFAULT_SERVICE_MAX_AGE_S,
) -> tuple[list[Transition], dict[str, Any]]:
    """Compare beat.json against thresholds and previous state, returning transitions and new state."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    svc_cfg = services_config if isinstance(services_config, dict) else {}

    prev_box = prev_state.get("box", "up") if isinstance(prev_state, dict) else "up"
    prev_services_raw = prev_state.get("services") if isinstance(prev_state, dict) else {}
    prev_services: dict[str, str] = (
        {str(k): str(v) for k, v in prev_services_raw.items()}
        if isinstance(prev_services_raw, dict)
        else {}
    )

    transitions: list[Transition] = []

    box_ts = _parse_iso(beat.get("box")) if isinstance(beat, dict) else None
    if box_ts is None:
        box_status = "down"
        box_reason = "missing or invalid beat.json"
    else:
        box_age_s = (now_utc - box_ts).total_seconds()
        if box_age_s > box_max_age_s:
            box_status = "down"
            box_reason = (
                f"last beat {_format_age(box_age_s)} ago "
                f"(limit {_format_age(box_max_age_s)})"
            )
        else:
            box_status = "up"
            box_reason = ""

    if prev_box != "down" and box_status == "down":
        transitions.append(
            Transition(
                target="box",
                status="down",
                message=f"[cloud-box] DOWN: box heartbeat stale ({box_reason})",
            )
        )
    elif prev_box == "down" and box_status == "up":
        transitions.append(
            Transition(
                target="box",
                status="recovered",
                message="[cloud-box] RECOVERED: box heartbeat is back",
            )
        )

    # When the box itself is down, beat.json isn't updating; preserve service states
    # so we don't spam N duplicate service-down alerts alongside the box-down alert.
    if box_status == "down":
        new_services = dict(prev_services)
    else:
        beat_services_raw = beat.get("services") if isinstance(beat, dict) else {}
        beat_services: dict[str, Any] = (
            beat_services_raw if isinstance(beat_services_raw, dict) else {}
        )
        new_services = {}

        # Registered services (services.json) are checked even if they have never beaten.
        for name in sorted(set(beat_services) | set(svc_cfg)):
            threshold = _service_threshold(name, svc_cfg, default_service_max_age_s)
            prev_svc = prev_services.get(name, "up")
            if name not in beat_services:
                svc_status = "down"
                svc_reason = "never sent a heartbeat (is it deployed and running?)"
                if prev_svc != "down":
                    transitions.append(
                        Transition(
                            target=name,
                            status="down",
                            message=f"[cloud-box] DOWN: service '{name}' {svc_reason}",
                        )
                    )
                new_services[name] = svc_status
                continue
            svc_ts = _parse_iso(beat_services[name])
            if svc_ts is None:
                svc_status = "down"
                svc_reason = "invalid heartbeat timestamp"
            else:
                svc_age_s = (now_utc - svc_ts).total_seconds()
                if svc_age_s > threshold:
                    svc_status = "down"
                    svc_reason = (
                        f"last beat {_format_age(svc_age_s)} ago "
                        f"(limit {_format_age(threshold)})"
                    )
                else:
                    svc_status = "up"
                    svc_reason = ""

            if prev_svc != "down" and svc_status == "down":
                transitions.append(
                    Transition(
                        target=name,
                        status="down",
                        message=f"[cloud-box] DOWN: service '{name}' heartbeat stale ({svc_reason})",
                    )
                )
            elif prev_svc == "down" and svc_status == "up":
                transitions.append(
                    Transition(
                        target=name,
                        status="recovered",
                        message=f"[cloud-box] RECOVERED: service '{name}' heartbeat is back",
                    )
                )
            new_services[name] = svc_status

    new_state = {
        "box": box_status,
        "services": new_services,
    }
    return transitions, new_state


def _load_json_if_exists(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    data = json.loads(text)
    return data if isinstance(data, dict) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cloud-box heartbeat watchdog checker")
    parser.add_argument("--beat", type=Path, required=True, help="Path to beat.json")
    parser.add_argument("--state", type=Path, required=True, help="Path to previous state.json")
    parser.add_argument("--services", type=Path, default=None, help="Path to services.json")
    parser.add_argument("--out-state", type=Path, default=None, help="Where to write updated state.json")
    parser.add_argument("--out-alerts", type=Path, default=None, help="Where to write alert lines")
    parser.add_argument("--now", type=str, default=None, help="Override current UTC ISO timestamp")
    parser.add_argument("--box-max-age", type=int, default=DEFAULT_BOX_MAX_AGE_S)
    parser.add_argument("--default-service-max-age", type=int, default=DEFAULT_SERVICE_MAX_AGE_S)
    args = parser.parse_args(argv)

    beat = _load_json_if_exists(args.beat)
    prev_state = _load_json_if_exists(args.state) or {}
    services_cfg = _load_json_if_exists(args.services) or {}
    now = _parse_iso(args.now) if args.now else None
    if args.now and now is None:
        print(f"Invalid --now timestamp: {args.now}", file=sys.stderr)
        return 2

    transitions, new_state = evaluate(
        beat,
        prev_state,
        services_cfg,
        now=now,
        box_max_age_s=args.box_max_age,
        default_service_max_age_s=args.default_service_max_age,
    )

    out_state_path = args.out_state or args.state
    out_state_path.parent.mkdir(parents=True, exist_ok=True)
    out_state_path.write_text(
        json.dumps(new_state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    lines = [t.message for t in transitions]
    if args.out_alerts is not None:
        args.out_alerts.parent.mkdir(parents=True, exist_ok=True)
        args.out_alerts.write_text(
            ("\n".join(lines) + "\n") if lines else "",
            encoding="utf-8",
        )

    for line in lines:
        print(line)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
