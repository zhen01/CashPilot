"""CashPilot evaluation harness: reproducible, offline by default, honest about what it can measure."""

from .common import strip_volatile
from .report import format_report
from .runner import MODES, run_evaluation

__all__ = ["MODES", "format_report", "run_evaluation", "strip_volatile"]
