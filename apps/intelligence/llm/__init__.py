from .base import (  # noqa: F401
    LlmBudgetExceeded, LlmCircuitOpen, LlmClient, LlmError, LlmMalformedResponse, LlmResult,
    LlmTimeout, LlmUsage, validate_against_schema,
)


def get_client():
    """Return the configured client. 'gemini' needs GEMINI_API_KEY; 'fake' is for tests only."""
    from apps.intelligence import conf

    name = conf.provider()
    if name == "gemini":
        from .gemini import GeminiClient

        return GeminiClient()
    if name == "fake":
        from .fake import FakeLLMClient

        return FakeLLMClient()
    raise LlmError(f"Unknown INTELLIGENCE_LLM_PROVIDER '{name}'")
