"""A test-only title filter for a senior-leadership product search.

It reproduces the filter that used to be hardcoded in boards.py, so the
regression cases learned from real runs (titles invented) still hold when a
user configures something like it. It is a fixture, not a default: a profile
with no `targeting.title_filter` filters nothing.
"""

LEADERSHIP = {"targeting": {"title_filter": {
    "levels": ["svp", "evp", "vp", "vice president", "head of", "chief", "cpo",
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
