"""Brand of a queue job, and which jobs one booking worker may touch.

GuestlistGo vs Playmaker is the same check the guest emails use
(source / promoter / brand == guestlistgo). A worker with no brand filter
still sees every job (the single shared lane). A worker with
AMY_WORKER_BRAND or AMY_WORKER_EXCLUDE_BRANDS only claims, recovers, and
alerts on its own jobs, so two workers can run on one box without taking
each other's in-flight booking.
"""
import os


def _guestlistgo_token(value):
    if not isinstance(value, str):
        value = str(value or "")
    return value.replace(" ", "").lower() == "guestlistgo"


def job_brand(raw):
    """'guestlistgo' or 'playmaker'. Same rules as worker_emails.hold_brand.

    source, promoter, brand, or hold_brand equal to guestlistgo (spaces
    ignored, any case) is GuestlistGo. Everything else is Playmaker.
    """
    raw = raw or {}
    if any(_guestlistgo_token(raw.get(key)) for key in ("source", "promoter", "brand", "hold_brand")):
        return "guestlistgo"
    return "playmaker"


def normalize_brand(value):
    """Lowercase brand token with spaces removed. Empty stays empty."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("brand must be a string")
    return value.strip().lower().replace(" ", "")


def _brand_list(value, field):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        parts = value.replace(";", ",").split(",")
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError(f"{field} must be a string or list of strings")
    out = []
    for part in parts:
        if not isinstance(part, str):
            raise ValueError(f"{field} must be a string or list of strings")
        brand = normalize_brand(part)
        if brand and brand not in out:
            out.append(brand)
    return out


def in_scope(raw, brand=None, exclude=()):
    """True when this job belongs to the worker's brand lane.

    No brand and no exclusions means every job (backward compatible).
    """
    if not brand and not exclude:
        return True
    got = job_brand(raw)
    if brand and got != brand:
        return False
    if got in set(exclude or ()):
        return False
    return True


def scope_from_env(env=None):
    """(brand or None, frozenset of excluded brands) from the worker env.

    AMY_WORKER_BRAND=guestlistgo claims only that brand.
    AMY_WORKER_EXCLUDE_BRANDS=guestlistgo (or AMY_WORKER_EXCLUDE_BRAND) claims
    every other brand. Unset means no filter.
    """
    env = os.environ if env is None else env
    raw_brand = env.get("AMY_WORKER_BRAND", "")
    brand = normalize_brand(raw_brand) or None
    exclude = _brand_list(env.get("AMY_WORKER_EXCLUDE_BRANDS", ""), "AMY_WORKER_EXCLUDE_BRANDS")
    for extra in _brand_list(env.get("AMY_WORKER_EXCLUDE_BRAND", ""), "AMY_WORKER_EXCLUDE_BRAND"):
        if extra not in exclude:
            exclude.append(extra)
    return brand, frozenset(exclude)


def scope_from_payload(payload):
    """(brand or None, exclude frozenset, active_only) from POST /queue/claim.

    brand="guestlistgo" or brand="playmaker".
    exclude_brand="guestlistgo" or exclude_brands=["guestlistgo", ...].
    active_only=true returns in-scope assigned jobs and never claims a new one
    (stall recovery). Omitted filters keep the historical unscoped claim.
    """
    payload = payload or {}
    if "brand" in payload and payload.get("brand") not in (None, ""):
        brand = normalize_brand(payload.get("brand")) or None
    else:
        brand = None
    exclude = []
    for field in ("exclude_brand", "exclude_brands"):
        if field not in payload:
            continue
        for item in _brand_list(payload.get(field), field):
            if item not in exclude:
                exclude.append(item)
    active = payload.get("active_only", False)
    if isinstance(active, str):
        if active.strip().lower() in ("1", "true", "yes"):
            active = True
        elif active.strip().lower() in ("0", "false", "no", ""):
            active = False
        else:
            raise ValueError("active_only must be a boolean")
    elif active in (0, 1):
        active = bool(active)
    elif not isinstance(active, bool):
        raise ValueError("active_only must be a boolean")
    return brand, frozenset(exclude), active


def claim_payload(limit=1, *, active_only=False, env=None):
    """Body for POST /queue/claim from this worker's env. Omits empty filters."""
    brand, exclude = scope_from_env(env)
    body = {"limit": limit}
    if brand:
        body["brand"] = brand
    if exclude:
        brands = sorted(exclude)
        body["exclude_brands"] = brands
        if len(brands) == 1:
            body["exclude_brand"] = brands[0]
    if active_only:
        body["active_only"] = True
    return body


def batch_slot(slot, brand=None, exclude=()):
    """Hourly batch key. Unscoped claims keep the historical slot name.

    A brand-scoped claim must not read or overwrite the other lane's batch.
    """
    if slot is None or (not brand and not exclude):
        return slot
    tag = brand or ("exclude:" + ",".join(sorted(exclude)))
    return f"{slot}|{tag}"
