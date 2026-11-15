"""Hardware-independent earliest-finish-time ranking. Durations are milliseconds."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Candidate:
    node_id: str
    local: bool
    ready_ms: float
    service_ms: float
    upload_ms: float = 0
    return_ms: float = 0
    cold_ms: float = 0
    margin_ms: float = 0

    @property
    def finish_ms(self):
        # Upload and existing work can overlap; never add both queue and upload.
        values = (self.ready_ms, self.service_ms, self.upload_ms, self.return_ms,
                  self.cold_ms, self.margin_ms)
        if any(not math.isfinite(v) or v < 0 for v in values) or self.service_ms == 0:
            raise ValueError("invalid candidate timing")
        return max(self.ready_ms, self.upload_ms) + self.cold_ms + self.service_ms + self.return_ms + self.margin_ms


def rank(candidates, tie_ms=5):
    ordered = sorted(candidates, key=lambda c: (c.finish_ms, c.node_id))
    if ordered:
        local = next((c for c in ordered if c.local and c.finish_ms <= ordered[0].finish_ms + tie_ms), None)
        if local:
            ordered.remove(local)
            ordered.insert(0, local)
    return ordered
