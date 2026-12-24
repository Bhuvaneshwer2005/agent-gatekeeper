# Deterministic check that a proposed purchase matches the real catalog.
#
# The SKU, category and amount on a transaction are all claims made by the
# buyer agent. The mandate validator compares those claims with the mandate,
# which only means something if the claims are true: an agent that declares
# an 8,999 electronics item as 1 rupee of footwear would otherwise pass every
# mandate rule. This check runs first, so everything after it is working
# with the merchant's own price and category.

from typing import List, Optional

from app.models.product import Product
from app.models.transaction import ProposedTransaction
from app.models.validation_result import ValidationResult, ValidationRule


def verify_against_catalog(
    transaction: ProposedTransaction, catalog: List[Product]
) -> Optional[ValidationResult]:
    """Return a decline if the transaction misstates the catalog, else None.

    A mismatch is declined rather than silently corrected: the false claim
    stays visible in the audit trail, and an agent is never charged an
    amount it didn't ask for. A transaction covers one unit of one SKU.
    """
    product = next((item for item in catalog if item.sku == transaction.sku), None)

    if product is None:
        return ValidationResult(
            approved=False,
            violated_rule=ValidationRule.UNKNOWN_SKU,
            detail=f"SKU '{transaction.sku}' is not in the merchant's catalog.",
        )

    # Exact comparison on purpose. Both sides are the same published price
    # rather than the result of arithmetic, so there is no rounding error to
    # allow for, and any tolerance would be room to underpay.
    if transaction.category != product.category or transaction.amount != product.price:
        return ValidationResult(
            approved=False,
            violated_rule=ValidationRule.CATALOG_MISMATCH,
            detail=(
                f"'{product.sku}' is listed as '{product.category}' at ₹{product.price:,.2f}, but the "
                f"request declared '{transaction.category}' at ₹{transaction.amount:,.2f}."
            ),
        )

    if product.stock < 1:
        return ValidationResult(
            approved=False,
            violated_rule=ValidationRule.OUT_OF_STOCK,
            detail=f"'{product.sku}' is out of stock.",
        )

    return None
