"""Request policy on the shared Haris AzureAIClient, not a new agent definition."""

from agent_framework.azure import AzureAIClient


class ReadOnlyAzureAIClient(AzureAIClient):
    async def _prepare_options(self, messages, options, **kwargs):
        # Fail before the base SDK can implicitly create an agent version.
        if not self.agent_version:
            raise ValueError("Read-only execution requires an existing live Haris agent version.")
        prepared = await super()._prepare_options(messages, options, **kwargs)
        # rc3 drops tool_choice when the local tools list is empty, even though
        # an existing server-side agent version can still have tools. Reinstate
        # the policy at the final wire-options boundary, for every model round.
        prepared.pop("tools", None)
        prepared.pop("parallel_tool_calls", None)
        prepared["tool_choice"] = "none"
        return prepared
