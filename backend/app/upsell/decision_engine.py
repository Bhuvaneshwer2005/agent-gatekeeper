# Orchestrates a full decision: run the deterministic checks first, always -
# the purchase against the catalog, then against the mandate - and only reach
# the LLM upsell engine if both approve.
#
# This ordering is the one hard rule the whole project depends on. It is
# enforced here in code - not by convention, not by trusting callers - so
# there is no path from an incoming transaction to an LLM call that skips
# validation.

from typing import Callable, Optional

from app.catalog.catalog_service import get_catalog
from app.models.decision import Decision
from app.models.mandate import Mandate
from app.models.transaction import ProposedTransaction
from app.models.validation_result import ValidationResult, ValidationRule
from app.upsell.upsell_engine import propose_upsell
from app.validator.catalog_validator import verify_against_catalog
from app.validator.mandate_validator import validate_mandate


def make_decision(
    mandate: Mandate,
    transaction: ProposedTransaction,
    already_spent: float = 0.0,
    reserve_budget: Optional[Callable[[], bool]] = None,
) -> Decision:
    """Validate a transaction against the catalog and its mandate, then decide
    on an upsell.

    transaction is always the real purchase. already_spent is what a
    registered mandate has used so far: the catalog check needs this
    purchase's own price, while the budget check needs the running total, so
    the two are kept apart until the first one has passed.

    reserve_budget claims the money on a registered mandate, returning False
    if it's no longer there. already_spent can be out of date by the time it
    is checked, so this is what actually stops simultaneous purchases from
    overspending. It runs after the other checks, so a refused purchase
    never holds budget, and before the slow LLM and Razorpay calls.

    A declined purchase returns immediately with no upsell and an empty
    llm_raw_responses list - there is nothing to upsell on a purchase that
    was never allowed to happen, and the LLM is never invoked to find out.
    """
    catalog = get_catalog()

    catalog_decline = verify_against_catalog(transaction, catalog)
    if catalog_decline is not None:
        return Decision(validation=catalog_decline, upsell=None, llm_raw_responses=[])

    cumulative = transaction.model_copy(update={"amount": already_spent + transaction.amount})
    validation = validate_mandate(mandate, cumulative)

    if not validation.approved:
        return Decision(validation=validation, upsell=None, llm_raw_responses=[])

    if reserve_budget is not None and not reserve_budget():
        return Decision(
            validation=ValidationResult(
                approved=False,
                violated_rule=ValidationRule.BUDGET_EXCEEDED,
                detail="Another purchase on this mandate used the remaining budget first.",
            ),
            upsell=None,
            llm_raw_responses=[],
        )

    # Given the cumulative figure too, so the headroom it computes is what's
    # left after this purchase, not what would be left if this were the
    # mandate's only purchase.
    upsell, raw_responses = propose_upsell(mandate, cumulative, catalog)
    return Decision(validation=validation, upsell=upsell, llm_raw_responses=raw_responses)
