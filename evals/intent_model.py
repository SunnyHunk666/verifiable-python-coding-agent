"""Usage and raw-reply capture for structured intent evaluations."""
from collections import Counter


class MeteredClient:
    def __init__(self, client, budget=None):
        self.client = client
        self.budget = budget
        self.calls = 0
        self.tokens = Counter()
        self.last_content = None

    @property
    def supports_responses_schema(self):
        return getattr(self.client, "supports_responses_schema", False) is True

    def chat(self, **kwargs):
        self.calls += 1
        from core.request_budget import request_budget
        token = request_budget.set(self.budget) if self.budget is not None else None
        try:
            reply = self.client.chat(**kwargs)
        finally:
            if token is not None:
                request_budget.reset(token)
        self.last_content = reply.get("content")
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            self.tokens[key] += (reply.get("usage") or {}).get(key, 0)
        return reply
