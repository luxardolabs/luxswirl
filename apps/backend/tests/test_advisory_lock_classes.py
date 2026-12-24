"""Each two-key advisory lock has a first key of its own: two locks sharing one would
hold each other up, or deadlock, for reasons neither names."""

import importlib
import pkgutil
from collections import Counter

import app.crud


def test_no_two_advisory_locks_share_a_first_key() -> None:
    keys = {
        f"{module.name}.{name}": value
        for module in pkgutil.iter_modules(app.crud.__path__)
        for name, value in vars(
            importlib.import_module(f"app.crud.{module.name}")
        ).items()
        if name.endswith("_LOCK_CLASS")
    }

    assert len(keys) >= 10
    shared = [key for key, held in Counter(keys.values()).items() if held > 1]
    assert [name for name, value in keys.items() if value in shared] == []
