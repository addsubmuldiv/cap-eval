"""Schedule each compact trial attempt against a fresh host lease."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
import time

from .trials import next_attempt, read_attempts, slots, update_resource_waits


@dataclass
class Queued:
    slot: object
    cards: int
    order: int
    number: int
    allowance: int
    deadline: float | None
    previous: tuple | None = None
    last_verdict: str = "missing"


def placement(record):
    receipt = record.get("resource_allocation")
    if not receipt:
        return None
    return (receipt["host"], tuple(f"{item['vendor']}:{item['id']}" for item in receipt.get("cards", ())))


def run_dynamic_trials(run_dir, plan, pending, tasks, candidates, run_attempt, resources, *, retry_infra, jobs, progress):
    manifest = plan.manifest
    if bind := getattr(resources, "bind", None):
        bind(run_dir)
    wait_seconds = manifest["quickstart"]["resource_wait_seconds"]
    allowed = set(pending)
    preferred = {}
    queue = []
    positions = {slot: index for index, slot in enumerate(pending)}
    for slot in slots(manifest):
        attempts = read_attempts(run_dir, manifest, slot, finalize_interrupted=slot in allowed)
        prior = attempts[-1] if attempts else None
        key = (slot.task_id, slot.repeat)
        if prior and prior.verdict in ("pass", "fail"):
            if found := placement(prior.record):
                preferred.setdefault(key, found)
        if slot not in allowed:
            continue
        allowance = 1 + manifest["infra_retries"] - len(attempts)
        if retry_infra and prior:
            allowance = max(allowance, 1)
        if prior and (prior.verdict != "infra_error" or allowance <= 0):
            if progress:
                progress("slot_finished", verdict=prior.verdict, reused=True)
            continue
        queue.append(Queued(slot, tasks[slot.task_id].get("cards", 0), positions[slot], next_attempt(attempts),
                            allowance, None,
                            placement(prior.record) if prior else None, prior.verdict if prior else "missing"))

    def finished(item, verdict):
        if progress:
            progress("slot_finished", verdict=verdict, reused=False)

    rescheduled = {item.slot for item in queue}
    active = {}
    blocked = []
    waiting = set()
    with ThreadPoolExecutor(max_workers=jobs) as workers:
        try:
            while queue or active:
                reserved = None
                for item in sorted(queue, key=lambda entry: (-entry.cards, entry.order)):
                    if len(active) >= jobs:
                        break
                    key = (item.slot.task_id, item.slot.repeat)
                    # Keep candidates for the same task and repeat on the same group when possible.
                    if any((a.slot.task_id, a.slot.repeat) == key for a, _ in active.values()):
                        continue
                    if item.deadline is None:
                        item.deadline = time.monotonic() + wait_seconds
                    lease = resources.acquire(item.cards, prefer=preferred.get(key), avoid=item.previous,
                                              reserved_host=reserved if item.cards else None, deadline=item.deadline)
                    if lease is None:
                        if time.monotonic() >= item.deadline:
                            queue.remove(item)
                            blocked.append({"task": item.slot.task_id, "candidate": item.slot.candidate_id,
                                            "repeat": item.slot.repeat, "cards": item.cards,
                                            "reason": "No eligible resource lease before the wait deadline."})
                            finished(item, item.last_verdict)
                        else:
                            if reserved is None and item.cards:
                                reserved = resources.reserve_host(item.cards)
                            if progress and item.slot not in waiting:
                                progress("waiting", slot=item.slot, cards=item.cards)
                                waiting.add(item.slot)
                        continue
                    queue.remove(item)
                    waiting.discard(item.slot)
                    if item.number > 1 and progress:
                        progress("retry", slot=item.slot, host=lease.host.address, devices=[c.index for c in lease.cards])
                    future = workers.submit(run_attempt, run_dir, plan, item.slot, item.number,
                                            tasks[item.slot.task_id], candidates[item.slot.candidate_id],
                                            jobs, progress, lease=lease)
                    active[future] = item, lease
                if not active:
                    if queue:
                        time.sleep(0.25)
                    continue
                done, _ = wait(active, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in done:
                    item, lease = active.pop(future)
                    record = None
                    try:
                        record = future.result()
                    finally:
                        resources.release(lease, record)
                    verdict = record["verdict"]
                    item.last_verdict = verdict
                    key = (item.slot.task_id, item.slot.repeat)
                    if verdict in ("pass", "fail") and (found := placement(record)):
                        preferred.setdefault(key, found)
                    if verdict == "infra_error" and item.allowance > 1:
                        item.allowance -= 1
                        item.number += 1
                        item.previous = placement(record)
                        item.deadline = None
                        queue.append(item)
                    else:
                        finished(item, verdict)
        finally:
            for future, (_, lease) in active.items():
                # The lease stays in place until container cleanup completes.
                record = None
                try:
                    if not future.cancel():
                        record = future.result()
                except Exception:
                    pass
                finally:
                    resources.release(lease, record)
    update_resource_waits(run_dir, rescheduled, blocked)
    return blocked
