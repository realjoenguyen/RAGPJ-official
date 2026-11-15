#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from typing import Optional


TASK_FILTER_VALUES = (
    "all",
    "active",
    "completed",
    "completed_success",
    "completed_fail",
    "error",
    "wrong_data",
    "wrong_data_tutorial",
    "wrong_data_evaluation",
    "state1_mismatch",
)


def normalize_task_filter(filter_name: Optional[str]) -> str:
    """Normalize detail/list filter name; fallback to all for unknown values."""
    if filter_name in TASK_FILTER_VALUES:
        return str(filter_name)
    return "all"
