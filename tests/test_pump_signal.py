"""Holder concentration must feed the pump signal on fresh tokens."""

import time
import uuid
from unittest.mock import MagicMock

from packages.common.models import Case
from workers.fetch.investigate import _calculate_signals


def _pump_value(holder_pct: float) -> float:
    evidence = {
        "top_holders": [{"address": f"H{i}", "percentage": holder_pct} for i in range(5)],
        "market": {"pair_created_at": (time.time() - 3600) * 1000},
    }
    signals = _calculate_signals(MagicMock(), Case(case_id=uuid.uuid4()), evidence)
    return next(s.signal_value for s in signals if s.signal_name == "narrative_pump_signal")


def test_concentrated_holders_lower_the_pump_score():
    assert _pump_value(5.0) == 0.6  # 25% held by top 5: age penalty only
    assert _pump_value(13.0) == 0.5  # 65%: above the 60% threshold
    assert _pump_value(18.0) == 0.4  # 90%: above the 80% threshold
