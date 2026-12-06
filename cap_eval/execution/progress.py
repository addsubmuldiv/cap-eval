"""Terminal rendering for runner progress events."""

from collections import Counter
from threading import Lock


class TerminalProgress:
    def __init__(self, stream):
        self.stream = stream
        self.lock = Lock()
        self.counts = Counter()
        self.total = 0

    def __call__(self, event, **fields):
        with self.lock:
            if event == "start":
                self.total = fields["total"]
                return
            if event == "slot_finished":
                self.counts[fields["verdict"]] += 1
                self.counts["completed"] += fields["verdict"] != "missing"
                self.counts["reused"] += fields["reused"]
            elif event == "retry":
                self.counts["retries"] += 1
            counts = self.counts
            summary = (f"{counts['completed']}/{self.total}  pass {counts['pass']}  fail {counts['fail']}  "
                       f"infra {counts['infra_error']}  verifier {counts['verification_error']}  pending {counts['pending']}  "
                       f"retry {counts['retries']}  reused {counts['reused']}")
            if event in ("phase", "retry", "waiting"):
                slot = fields["slot"]
                devices = ",".join(map(str, fields.get("devices", ()))) or "—"
                unit = fields.get("resource_unit", "card(s)")
                detail = f"waiting for {fields['cards']} {unit}" if event == "waiting" else fields.get("phase", "retry")
                summary += f"  {slot.task_id}/{slot.candidate_id} #{slot.repeat}  {fields.get('host', 'local')} [{devices}]  {detail}"
            print(summary, file=self.stream, flush=True)
