"""Agent model run-option selection."""

import logging
from core import config

logger = logging.getLogger(__name__)


def select_agent_model() -> str:
    """The current harness uses one FinOps agent for every intent."""
    return config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or "gpt-4o"


def _build_run_options(model_name: str) -> dict:
    """Build the options dict for agent.run(), including reasoning params for supported models."""
    options = {"store": True}
    if config.is_reasoning_model(model_name):
        options["reasoning"] = {"effort": config.REASONING_EFFORT}
        options["text"] = {"verbosity": config.REASONING_VERBOSITY}
        logger.info("Run options for model %s: %s", model_name, options)
    return options
