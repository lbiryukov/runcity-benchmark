"""Failures that are not the model's: they must never be scored as an unsolved riddle."""
from __future__ import annotations


class InfraError(RuntimeError):
    """A request kept failing for reasons unrelated to the model or the task (network, 5xx, overload).

    The task gets status `infra_error`, is left out of every score and is run again on `--resume`.
    """


class PauseRun(RuntimeError):
    """Going on is pointless until a person acts: a budget is spent or a key is rejected.

    The run stops where it is, keeps its state and notifies the operator; `--resume` continues it.
    """


class ContextOverflow(RuntimeError):
    """The conversation no longer fits the model's context window. This one is a task outcome."""


_BILLING = ("PaymentRequiredError", "EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError",
            "LinkedOrganizationSpendLimitReachedError", "OrganizationOnHoldError")


def call_claude(client, **kwargs):
    """`messages.create` with every failure sorted into pause / infrastructure / context overflow."""
    import anthropic
    try:
        return client.messages.create(**kwargs)
    except anthropic.APIStatusError as e:
        text = f"Anthropic API: HTTP {e.status_code}: {e.message}"
        if e.status_code in (401, 402, 403) or type(e).__name__ in _BILLING:
            raise PauseRun(text) from e
        if e.status_code == 400 and "prompt is too long" in str(e.message).lower():
            raise ContextOverflow(text) from e
        raise InfraError(text) from e          # 429, 5xx, 529 after the SDK's own retries; other 4xx are harness faults
    except anthropic.APIConnectionError as e:  # includes timeouts
        raise InfraError(f"Anthropic API: connection: {e}") from e
