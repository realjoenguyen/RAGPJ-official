#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import re
from typing import Optional


def parse_result_score(result_content: Optional[str]) -> Optional[float]:
    if result_content is None:
        return None
    text = str(result_content).strip()
    if not text:
        return None

    first_line = text.split("\n")[0].strip()
    if first_line.lower().startswith("score:"):
        first_line = first_line[6:].strip()
    try:
        return float(first_line.replace(",", ".").split()[0])
    except Exception:
        pass

    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def is_zero_score(value: Optional[float]) -> bool:
    if value is None:
        return False
    try:
        return abs(float(value)) < 1e-12
    except Exception:
        return False
