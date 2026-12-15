"""An arbitrary title filter for tests: senior titles in one function.

The regression cases in test_boards.py (titles invented) were learned from
real runs of a filter shaped like this one: level words that mislead, and
off-function titles that carry a senior word. It is a fixture, not a default:
a profile with no `targeting.title_filter` filters nothing.
"""

FILTER = {"targeting": {"title_filter": {
    "levels": ["svp", "evp", "vp", "vice president", "head of", "chief", "coo",
               "general manager", "gm", "president", "director",
               "fractional", "interim"],
    "exclude": [
        "associate", "assistant", "deputy", "apprentice", "intern",
        "engineer", "engineering", "software", "devops", "sre",
        "infrastructure", "security", "sales", "account executive",
        "marketing", "brand", "content", "seo", "recruiter", "recruiting",
        "recruitment", "talent", "people", "human resources", "hr", "legal",
        "counsel", "paralegal", "tax", "audit", "controller", "accounting",
        "accountant", "payroll", "design", "designer", "creative", "art",
        "ux", "ui", "research scientist", "data science", "data scientist",
        "analytics", "machine learning", "customer support", "support",
        "success", "nurse", "clinical", "facilities", "workplace",
        "communications", "public relations", "investor relations",
        "underwriter", "collections", "risk", "operations",
        "program management", "corporate development", "partnership",
        "partnerships", "consulting", "account management",
        "accounts management", "servicing", "architecture", "chief of staff",
        "procurement", "vendor", "business development"],
}}}
