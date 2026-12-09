"""Bounded diagnostic vocabulary, never arbitrary API response text."""

VALIDATION_FIELDS = frozenset({
    "project", "issuetype", "summary", "description", "components", "priority",
    "labels", "reporter", "assignee", "parent", "fixVersions", "versions",
    "security", "environment", "duedate",
})
# Intentionally narrower than JiraClient's syntactic code filter: an arbitrary
# uppercase token could still contain sensitive data. Expand with known codes.
ERROR_CODES = frozenset({
    "BAD_INPUT", "VALIDATION_ERROR", "INVALID_INPUT", "INVALID_VALUE",
    "NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "PERMISSION_DENIED",
    "RATE_LIMITED", "rate_limited", "ratelimited",
})


def validation_details(fields=(), codes=()):
    """Filter at both journal capture and log projection; cap each list at eight."""
    def bounded(values, allowed):
        if not isinstance(values, (list, tuple)):
            return ()
        return tuple(sorted({v for v in values[:100]
                             if isinstance(v, str) and v in allowed})[:8])

    return bounded(fields, VALIDATION_FIELDS), bounded(codes, ERROR_CODES)
