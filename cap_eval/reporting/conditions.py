"""Conditions shared by reports for one run and comparisons across archived runs."""

import re

from ..accounting.pricing import model_has_multiple_tiers, select_rule
from ..storage import json_digest


def isolation_level(receipt):
    if not isinstance(receipt, dict):
        return "unrecorded"
    engine = receipt.get("engine")
    if engine == "benchflow-docker" and receipt.get("verifier") == "separate":
        return "container"
    if (engine == "docker" and re.fullmatch(r"sha256:[0-9a-f]{64}", str(receipt.get("image")))
            and receipt.get("verifier") == "separate-container"):
        return "container"
    return "host" if engine in ("host", "local-process") else "unverified"


def confirmed_model(sample):
    return sample["model"] != "unknown-model" and sample.get("model_source") not in ("request", "unreported")


def usage_models(usage):
    samples = usage.get("observations", [])
    if samples:
        return ({s["model"] for s in samples if confirmed_model(s)},
                {s["model"] for s in samples if not confirmed_model(s)})
    names = set(usage["by_model"])
    return names - {"unknown-model"}, names & {"unknown-model"}


def accelerator_profile(allocation, count):
    """Describe the measured hardware without the physical device identifiers."""
    if not isinstance(allocation, dict) or not isinstance(allocation.get("host"), str) or not allocation["host"].strip():
        return None
    cards = allocation.get("cards")
    if not isinstance(cards, list) or len(cards) != count:
        return None
    fields = ("vendor", "model", "driver")
    for card in cards:
        if (not isinstance(card, dict) or type(card.get("index")) is not int or card["index"] < 0
                or any(not isinstance(card.get(key), str) or card[key].strip().lower() in ("", "unknown")
                       for key in (*fields, "id"))):
            return None
    if len({card["id"] for card in cards}) != count or len({card["index"] for card in cards}) != count:
        return None
    return sorted(tuple(card[key] for key in fields) for card in cards)


def scored_placement(row, count):
    """Bind the scored attempt to the exact host and allocation for its repeat."""
    allocation = row.get("resource_allocation")
    receipt = row["isolation"] if isinstance(row.get("isolation"), dict) else {}
    host = receipt.get("docker_host")
    if not isinstance(host, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(host.get("daemon_id_sha256"))):
        return None
    if accelerator_profile(allocation, count) is None:
        return None
    return json_digest({"allocation": {key: value for key, value in allocation.items() if key != "lease_id"},
                        "daemon": host["daemon_id_sha256"], "endpoint": receipt.get("remote_host_sha256"),
                        "devices": receipt.get("devices", [])})


def task_conditions(manifest, task, rows, prices, attempts=None):
    pins = [*manifest.get("pinned_files", []), *task.get("pinned_files", [])]
    valid = [row for row in rows if row["verdict"] in ("pass", "fail")]
    attempts = [r for r in rows if r["verdict"] != "missing"] if attempts is None else attempts
    levels, runtime_ids, jobs, timing_bases = set(), set(), set(), set()
    models, unconfirmed, routes, gaps, meter_gaps = set(), set(), {}, set(), set()
    reviewer_models = set()
    reviewer_routes = set()
    scheduler = manifest.get("quickstart", {}).get("scheduler")
    cards = task.get("cards", 0)
    placements = set()
    hardware = set()
    native_budget = task["backend"] == "benchflow" and bool(task.get("benchflow_target", {}).get("sha256"))
    if not valid:
        gaps.add("missing_valid_trials")
    if task["backend"] == "benchflow" and not native_budget:
        gaps.add("benchflow_target_unrecorded")
    if any(row.get("attempts", 0) > 1 + manifest["infra_retries"] for row in rows):
        gaps.add("retry_budget_exceeded")
    for row in attempts:
        receipt = row["isolation"] if isinstance(row.get("isolation"), dict) else {}
        level = isolation_level(receipt)
        levels.add(level)
        if scheduler:
            allocation = row.get("resource_allocation")
            if isinstance(allocation, dict) and allocation:
                placements.add(json_digest({key: value for key, value in allocation.items() if key != "lease_id"}))
            profile = accelerator_profile(allocation, cards)
            if profile is None:
                gaps.add("resource_allocation_unrecorded")
            else:
                hardware.add(json_digest(profile))
        if level == "container":
            protocol = dict(receipt)
            if str(protocol.get("web_search", "")).startswith("disabled-by-"):
                protocol["web_search"] = "disabled"
            if scheduler and isinstance(protocol.get("docker_host"), dict):
                # Exact placement is checked separately within each scored pair.
                protocol.pop("devices", None)
                protocol.pop("remote_host_sha256", None)
                protocol["docker_host"] = {key: value for key, value in protocol["docker_host"].items()
                                           if key != "daemon_id_sha256"}
            runtime_ids.add(json_digest(protocol))
        else:
            gaps.add("isolation_unverified")
        if row.get("source") == "interrupted":
            gaps.add("interrupted_attempt")
        elif row.get("source") != "run":
            gaps.add("external_judgment")
        if receipt.get("web_search") == "unverified-custom-command" and receipt.get("network") != "none":
            gaps.add("search_policy_unverified")
        if type(row.get("jobs")) is int and row["jobs"] > 0:
            jobs.add(row["jobs"])
        else:
            gaps.add("jobs_unrecorded")
        timing = row.get("timing", {})
        if timing.get("candidate_seconds") is None:
            meter_gaps.add("timing_unrecorded")
        else:
            timing_bases.add("agent" if "agent_wall_seconds" in timing or task["backend"] == "benchflow" else "command")
        if row.get("evidence_trust") == "mixed":
            gaps.add("mixed_verifier")
        elif row.get("evidence_trust") == "cooperative":
            gaps.add("cooperative_verifier")
        if task.get("reviewer") and "reviewer_usage" in row:
            review_usage = row["reviewer_usage"] or {"by_model": {}}
            actual, uncertain = usage_models(review_usage)
            reviewer_models.update(actual)
            if not actual or uncertain:
                gaps.add("reviewer_model_unconfirmed")
            route_id = review_usage.get("route_sha256")
            observed_routes = set()
            if review_usage.get("provenance") == "host_relay" and re.fullmatch(r"[0-9a-f]{64}", str(route_id)):
                observed_routes = {(sample["model"], sample.get("provider", ""), route_id)
                                   for sample in review_usage.get("observations", []) if confirmed_model(sample)}
            reviewer_routes.update(observed_routes)
            if not observed_routes or {model for model, _, _ in observed_routes} != actual:
                gaps.add("reviewer_route_unconfirmed")
        if task["backend"] == "benchflow" and not receipt.get("image"):
            gaps.add("backend_image_unrecorded")
        dependencies = receipt["host_dependencies"] if isinstance(receipt.get("host_dependencies"), dict) else {}
        if "host_dependencies" in receipt:
            if not dependencies or ("coverage" in dependencies and dependencies.get("coverage") != "complete"):
                gaps.add("host_dependencies_unrecorded")
        elif receipt.get("engine") == "docker":
            if not receipt.get("docker_host"):
                gaps.add("docker_host_unrecorded")
            if receipt.get("forwarded_env"):
                gaps.add("forwarded_env_unverified")
        usage = row["usage"]
        source = str(usage.get("source", ""))
        provenance = usage.get("provenance")
        legacy_client = provenance is None and (
            source in ("codex", "codex_rollouts", "claude-code", "self_reported") or source.endswith("_codex_native")
        )
        if provenance in ("native_cli", "command_reported") or legacy_client:
            meter_gaps.add("client_metering")
        observed, fallback = usage_models(usage)
        models.update(observed)
        unconfirmed.update(fallback)
        if fallback:
            meter_gaps.add("actual_model_unconfirmed")
        for sample in usage.get("observations", []):
            if not confirmed_model(sample):
                continue
            # Keep observed service tier and the applied pricing tier separate when a user overrides the latter.
            service = sample.get("service_tier")
            service = {"default": "standard", "fast": "priority"}.get(service, service)
            matched = select_rule(prices, sample) if prices else None
            tier = sample.get("price_tier")
            if not tier and isinstance(matched, tuple):
                tier = matched[1].get("tier", "standard")
            route = (sample.get("provider"), service, tier, sample.get("billing"))
            routes.setdefault(sample["model"], set()).add(route)
            if (not service and not sample.get("price_tier") and tier in (None, "standard")
                    and model_has_multiple_tiers(prices, sample)):
                meter_gaps.add("service_tier_unrecorded")
    paired = {}
    if scheduler:
        for row in valid:
            repeat = row.get("repeat")
            placement = scored_placement(row, cards)
            if type(repeat) is not int or repeat < 1 or str(repeat) in paired or placement is None:
                gaps.add("resource_pairing_unrecorded")
            else:
                paired[str(repeat)] = placement
    result = {
        "inputs": {key: task[key]["sha256"] for key in (
            ("benchflow_target",) if task["backend"] == "benchflow" else ("prompt", "workspace")) if key in task},
        "backend": task["backend"], "verifier": task.get("verifier"), "verifier_files": task.get("verifier_files", []),
        "pinned_files": sorted((f["path"], f["sha256"]) for f in pins),
        "task_environment": task.get("environment", {}), "environment": manifest.get("environment", {}),
        "timeout_seconds": task.get("timeout_seconds", manifest["timeout_seconds"]),
        "verifier_timeout_seconds": None if native_budget else task.get("verifier_timeout_seconds", manifest["verifier_timeout_seconds"]),
        "verifier_timeout_basis": "benchflow_target" if native_budget else "manifest",
        "metrics": task.get("metrics", {}),
        "infra_retries": manifest["infra_retries"], "schedule": manifest.get("schedule", "listed"),
        "cache_policy": manifest.get("cache_policy", "observed"),
        "jobs": sorted(jobs), "timing_basis": sorted(timing_bases),
        "adapter_overhead_seconds": manifest.get("adapter_overhead_seconds", 0) if task.get("adapter") else 0,
        "sandbox": task.get("sandbox"), "resources": task.get("resources"), "pass_env": manifest.get("pass_env", []),
        "runtime": None if levels == {"container"} else manifest.get("runtime"),
        "observed_isolation": sorted(runtime_ids), "isolation_levels": sorted(levels),
        "observed_models": sorted(models), "unconfirmed_models": sorted(unconfirmed),
        "routes": {model: sorted(values, key=str) for model, values in routes.items()}, "gaps": sorted(gaps),
        "meter_limitations": sorted(meter_gaps),
    }
    scored_sources = {key: source for key, source in task.get("metric_sources", {}).items() if key in result["metrics"]}
    if scored_sources:
        result["metric_sources"] = scored_sources
    if task.get("reviewer"):
        result["reviewer_protocol"] = task["reviewer"]
        result["reviewer_models"] = sorted(reviewer_models)
        result["reviewer_routes"] = sorted(reviewer_routes)
    if scheduler:
        result["cards"] = cards
        result["allocation_policy"] = scheduler
        result["observed_placement"] = sorted(placements)
        result["paired_placement"] = paired
        result["observed_hardware"] = sorted(hardware)
    return result


def assess(left, right):
    observed = {"observed_models", "unconfirmed_models", "routes", "gaps", "meter_limitations", "isolation_levels",
                "observed_isolation", "runtime", "timing_basis", "jobs", "reviewer_models", "reviewer_routes",
                "observed_placement", "paired_placement", "observed_hardware"}
    conflicts = [key for key in dict.fromkeys((*left, *right))
                 if key not in observed and left.get(key) != right.get(key)]
    gaps = set(left["gaps"]) | set(right["gaps"])
    a, b = left["observed_isolation"], right["observed_isolation"]
    if len(a) > 1 or len(b) > 1 or (a and b and a != b):
        conflicts.append("observed_isolation")
    if left["runtime"] and right["runtime"] and left["runtime"] != right["runtime"]:
        conflicts.append("runtime")
    for key in ("timing_basis", "jobs"):
        a, b = left[key], right[key]
        if len(a) > 1 or len(b) > 1 or (a and b and a != b):
            conflicts.append(key)
    a, b = left.get("reviewer_models", []), right.get("reviewer_models", [])
    if len(a) > 1 or len(b) > 1 or (a and b and a != b):
        conflicts.append("reviewer_models")
    a, b = left.get("reviewer_routes", []), right.get("reviewer_routes", [])
    if len(a) > 1 or len(b) > 1 or (a and b and a != b):
        conflicts.append("reviewer_routes")
    a, b = left.get("observed_hardware", []), right.get("observed_hardware", [])
    if len(a) > 1 or len(b) > 1 or (a and b and a != b):
        conflicts.append("observed_hardware")
    a, b = left.get("paired_placement", {}), right.get("paired_placement", {})
    if any(a[repeat] != b[repeat] for repeat in a.keys() & b.keys()):
        conflicts.append("observed_placement")
    if a.keys() != b.keys():
        gaps.add("resource_pairing_unrecorded")
    for model in left["routes"].keys() & right["routes"].keys():
        a, b = left["routes"][model], right["routes"][model]
        for i, key in enumerate(("provider", "service_tier", "price_tier", "billing_mode")):
            x, y = ({r[i] for r in routes if r[i] is not None} for routes in (a, b))
            if x and y and x != y and key not in conflicts:
                conflicts.append(key)
    if not left["isolation_levels"] or not right["isolation_levels"]:
        gaps.add("missing_valid_trials")
    return conflicts, sorted(gaps)
