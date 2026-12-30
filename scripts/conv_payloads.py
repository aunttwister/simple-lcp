#!/usr/bin/env python3
"""Offline conversation payload maintenance (phase 3).

Usage:
    python3 scripts/conv_payloads.py --db PATH [--json] \\
        {backfill,verify,reclaim,hydrate} [--batch-size N] \\
        [--max-batches M] [--after-id ID]

``--max-batches 0`` runs until done; the default is one bounded batch, with
``next_after`` printed for resuming on a later invocation.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.conv_payloads import main

if __name__ == "__main__":
    raise SystemExit(main())
