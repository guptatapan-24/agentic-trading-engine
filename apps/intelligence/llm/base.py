"""Provider-agnostic LLM interface. The LLM never computes numbers (R3): callers validate its JSON."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class LlmError(Exception):
    """Any provider failure. Always caught by callers: intelligence fails open (R2)."""


class LlmTimeout(LlmError):
    pass


class LlmMalformedResponse(LlmError):
    """Response was not parseable JSON."""

    def __init__(self, message, raw_text=""):
        super().__init__(message)
        self.raw_text = raw_text


class LlmCircuitOpen(LlmError):
    pass


class LlmBudgetExceeded(LlmError):
    pass


@dataclass
class LlmUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


@dataclass
class LlmResult:
    parsed: object
    raw_text: str
    usage: LlmUsage = field(default_factory=LlmUsage)
    model: str = ""
    latency_ms: int = 0


class LlmClient(ABC):
    provider = ""

    @abstractmethod
    def generate_json(self, system, user, schema, model) -> LlmResult:
        """Return parsed JSON for `user` under `system`. Raises LlmError subclasses."""


def validate_against_schema(parsed, schema):
    """Local re-validation (R11): the provider only supports a subset of JSON Schema."""
    from jsonschema import Draft202012Validator

    errors = sorted(Draft202012Validator(schema).iter_errors(parsed), key=lambda e: list(e.path))
    return [f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors]
