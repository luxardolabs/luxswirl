"""What a synthetic script is called with: `run_check(page, target, params)`.

A script written for `page` alone, or for `page` and `target`, is called with those. The
server reads which as a script is saved, and the agent as it calls it, from the one list
of names here.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from typing import Any

# The parameters of `run_check`, in their order.
PARAMETERS = ("page", "target", "params")
# The most of a check's parameters, as JSON.
MAX_PARAMS_CHARS = 16_384
MAX_SCRIPT_SECRETS = 20

SIGNATURE = (
    "run_check() takes page, or page and target, or page, target and params, in that "
    "order and by those names"
)


def parameters_taken(names: Sequence[str]) -> int:
    """How many of `PARAMETERS` a `run_check` whose positional parameters are `names`
    takes; 0 when it is written for anything else."""
    named = tuple(names)
    return len(named) if named and named == PARAMETERS[: len(named)] else 0


def parameters_of(function: ast.AsyncFunctionDef | ast.FunctionDef) -> list[str]:
    """The positional parameters of a script's function, by name."""
    return [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]


class ScriptParams(dict[str, Any]):
    """A check's `script_params` as its script reads them, `params["path"]`, with the
    stored secrets it was given beside them: `params.secrets["login"]`."""

    def __init__(self, params: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        super().__init__(params)
        self.secrets = dict(secrets)

    def __repr__(self) -> str:
        """The parameters, and the names of the secrets: a script may print it."""
        return f"ScriptParams({dict(self)!r}, secrets={sorted(self.secrets)!r})"
