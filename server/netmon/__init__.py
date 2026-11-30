"""Network panel: host bandwidth (kernel interface counters) and device heartbeats with a
φ-accrual failure detector. See README.md."""

from netmon.service import NetMonService, get_netmon

__all__ = ["NetMonService", "get_netmon"]
