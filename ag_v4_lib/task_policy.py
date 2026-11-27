"""Apply the existing dynamic-recipe policy to registered argv tasks."""
from __future__ import annotations

import json
import shlex
from pathlib import Path

from .review_board import _bounded_review_read


def check_task_definitions(definitions: dict, policy: dict) -> None:
    from .supervisor import _is_standard_preset_recipe
    if policy.get('allow_dynamic_slot_recipes', policy.get('policy_mode') == 'turbo') is True:
        return
    for name, argv in definitions.items():
        if not _is_standard_preset_recipe(shlex.join(argv)):
            raise ValueError('POLICY_DENIED: registered ' + name + ' requires dynamic slot recipes under the current policy.')


def current_task_policy(state_root: Path) -> dict:
    raw = _bounded_review_read(state_root, '_supervisor/host_policy.json', 256 * 1024, missing_ok=True)
    policy = json.loads(raw) if raw else {'policy_mode': 'standard'}
    if not isinstance(policy, dict):
        raise ValueError('POLICY_DENIED: invalid host policy')
    return policy
