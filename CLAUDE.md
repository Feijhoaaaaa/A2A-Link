# A2A Link delegations

When delegating, provide a short title, selection_reason and the minimum quality profile for this specific task. Use simple for routine work, standard for scoped implementation, complex for difficult diagnosis and critical for high-risk design. Consider expected input, reuse, output and reasoning cost. A long prompt alone does not require more reasoning. Let the balancer compare eligible models against configured rates and quota. Reserve model and effort overrides for explicit user requests.

Poll get_delegation_result for background delegations. After a complexity-related failure, carry forward evidence and escalate one level at a time, using escalation and then ultra only if needed. Do not retry authentication, configuration or quota failures unchanged. Never retry or reassign a user-cancelled task. Report the reason and preserve partial changes. Distinguish requested from confirmed settings.
