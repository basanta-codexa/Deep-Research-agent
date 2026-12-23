"""Deterministic source-authority tiers.

No model, no prompt, no argument: the same URL always gets the same tier. The
tier is used in two places with different jobs:

  * retrieval prefers primary/community results over aggregators and unknown
    blogs when several search hits could answer the sub-question;
  * the writer and quality gate down-rank low-authority sources instead of
    pretending a tutorial farm and a language reference weigh the same.

It is a heuristic, not a truth score. A primary source can still be wrong, and
an unknown domain can be excellent; the tier only decides ordering and how much
corroboration an important claim needs.
"""

from __future__ import annotations

from urllib.parse import urlsplit

PRIMARY_DOMAINS = (
    "docs.python.org",
    "peps.python.org",
    "docs.djangoproject.com",
    "docs.pytest.org",
    "developer.mozilla.org",
    "learn.microsoft.com",
    "docs.oracle.com",
    "kubernetes.io",
    "postgresql.org",
    "sqlite.org",
    "rfc-editor.org",
    "w3.org",
    "ietf.org",
    "nginx.org",
    "apache.org",
    "docker.com",
    "docs.aws.amazon.com",
    "cloud.google.com",
    "developer.hashicorp.com",
    "docs.github.com",
    "git-scm.com",
    "man7.org",
    "gnu.org",
    "openssl.org",
    "owasp.org",
    "nist.gov",
    "cwe.mitre.org",
    "docs.rs",
    "doc.rust-lang.org",
    "go.dev",
    "pkg.go.dev",
    "docs.npmjs.com",
    "nodejs.org",
)
COMMUNITY_DOMAINS = (
    "stackoverflow.com",
    "stackexchange.com",
    "github.com",
    "discuss.python.org",
)
AGGREGATOR_PATTERNS = (
    "runebook.dev",
    "tutorialspoint",
    "geeksforgeeks",
    "w3schools",
    "baeldung",
    "medium.com",
    "dev.to",
    "realpython",
    "superfastpython",
    "pythontutorial",
    "pythonguides",
    "askpython",
    "pythonpool",
    "studytonight",
    "programiz",
    "scaler.com",
    "favtutor",
    "codementor",
    "stackabuse",
    "freecodecamp",
    "golinuxcloud",
    "tutorial",
)

TRUST_TIERS = ("primary", "community", "unknown", "aggregator")
# Lower is better. Used to sort search hits and writer evidence so weak
# sources are not silently presented on equal footing with primary docs.
TRUST_RANK = {tier: rank for rank, tier in enumerate(TRUST_TIERS)}


def source_tier(url: str) -> str:
    """Deterministic trust tier. No model, no prompt, no argument."""
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    if any(host == domain or host.endswith("." + domain) for domain in PRIMARY_DOMAINS):
        return "primary"
    if host.endswith(".gov") or host.endswith(".edu"):
        return "primary"
    if any(host == domain or host.endswith("." + domain) for domain in COMMUNITY_DOMAINS):
        return "community"
    if any(pattern in host for pattern in AGGREGATOR_PATTERNS):
        return "aggregator"
    return "unknown"


def trust_rank(tier: str) -> int:
    """Numeric rank for sorting; unknown tiers sort with `unknown`."""
    return TRUST_RANK.get(tier, TRUST_RANK["unknown"])


def rank_search_results(results):
    """Stable order: authoritative tiers first, original relevance within a tier.

    The caller passes objects with a `.url` attribute (e.g. SearchResult). This
    is intentionally a pure function so retrieval ranking is testable without
    network access.
    """
    return sorted(
        results,
        key=lambda result: trust_rank(source_tier(result.url)),
    )
