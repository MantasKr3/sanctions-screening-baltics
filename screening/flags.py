"""Every flag a decision can carry, with the lowest status it forces and its description.

Flags that force `review` have no switch in config.
"""

from screening.models import RiskFlag

# name: (lowest status it forces, or None for information only; description template)
CATALOGUE: dict[str, tuple[str | None, str]] = {
    "source_stale": ("review", "Binding list {source} is stale ({reason})."),
    "list_skipped": (None, "List {source} was skipped through SCREENING_SKIP_LISTS, so it was neither screened nor checked for freshness."),
    "error": ("review", "Screening failed: {error}"),
    "register_unavailable": ("review", "The {country} register snapshot is stale or missing; the registration number and owners could not be verified."),
    "resolved_by_name": (None, "No registration number given; resolved by name to {code}."),
    "name_only": ("review", "{reason} Only the name was screened."),
    "not_in_register": ("review", "Registration number {code} is not in the {country} register; only the name was screened."),
    "request_information": ("review", "{ask}"),
    "register_status": ("review", "Register status: {status}. A supplier that is closed or winding down needs a person to look."),
    "name_mismatch": ("review", "Input name differs from the register name {register_name!r} (similarity {similarity:.2f}); both were screened."),
    "parties_not_screened": (None, "Owners, directors and beneficial owners were not screened for trigger {trigger!r} (configuration)."),
    "owner_conflict": ("review", "Declared owners differ from the register; all of them were screened."),
    "owners_not_verified": (None, "The register publishes no owner names for this company and the supplier declared none, so owners were not checked."),
    "owners_not_verified_foreign": ("review", "The company has {count} foreign participant(s) whose names are not public."),
    "chain_unresolved": (None, "Owner {owner} is a legal entity outside LT, LV, EE; its own owners were not checked."),
    "chain_unresolved_high_risk": ("review", "Owner {owner} is registered in high-risk country {country}."),
    "chain_unresolved_material": ("review", "Corporate owners outside the low-risk countries hold {share}% together (an unknown share counts as 100%), and their own owners are not known."),
    "type_conflict": ("review", "The {field} is entered as a person but holds a legal form; it was screened as a company too."),
    "changed_after_finding": ("review", "Supplier data changed after an unreviewed finding."),
    "register_not_covered": (None, "{country} is outside the register scope; only names were screened and owners come from the declaration."),
    "listed_owner_near_threshold": ("review", "Listed owners hold a share close to the ownership threshold."),
    "register_sanctions_link": ("review", "The {country} register notes that {role} {party} is on {list_name}{programme}."),
    "watch_list_match": ("review", "Watch-list match for {subject}: {matched!r} on {source}."),
    "unusual_characters": ("review", "The {field} contains {what}; it was screened with them removed or read by shape."),
    "long_name": ("review", "The {field} has {words} words; names this long are unusual, so a person checks it."),
}


def make(flag: str, link: str | None = None, /, **fields) -> RiskFlag:
    return RiskFlag(flag=flag, description=CATALOGUE[flag][1].format(**fields), link=link)


def lowest_status(name: str) -> str | None:
    return CATALOGUE[name][0]
