"""Every listing must charge the buyer for shipping and carry a real package.

Kiley's standing rule. A listing with no package weight or size makes eBay
default the label to 1 oz and 1x1x1 in, and a non-card listing on the free
Standard Envelope policy means the buyer pays nothing for postage - both have
cost her money on items that sold. Only trading cards may ship free, and
only raw ones: a graded slab cannot go in an envelope (a graded Tacko Fall
sold on the free envelope policy on 2026-12-04 and Kiley paid parcel postage).

This module is the single place that knows the rule: ``create`` and
``publish`` refuse listings that break it, and ``shipping-audit`` sweeps every
active listing on the account (however it was made) and repairs them.
"""

from __future__ import annotations

from typing import Any

from .client import EbayClient

#: Trading card categories - the only ones allowed free Standard Envelope shipping.
CARD_CATEGORIES = frozenset({"261328", "261329", "183454", "183050"})

#: Buyer-paid calculated USPS Ground Advantage, 2 business days.
BUYER_PAID_POLICY = "253136828026"

#: Listings Kiley explicitly approved for free shipping, by SKU or item id.
#: The package rule still applies to them; only the free-policy check is
#: waived. Add one only on her explicit word for that listing.
APPROVED_FREE: dict[str, str] = {
    "BOOK-LENIN-1939-OGIZ-ENGLISH": "Kiley, 2026-12-13: $300 with free shipping",
    "BOOK-SOVIET-YOUTH-FINE-ART-1961": "Kiley, 2026-12-13: $200 with free shipping",
}


def approved_free(*keys: str) -> bool:
    return any(k and k in APPROVED_FREE for k in keys)


MAGAZINE_CATEGORIES = frozenset({"280", "64488"})

#: Package used when repairing a listing that has none, by category.
REPAIR_PACKAGES: dict[str, dict[str, float]] = {
    "280": {"oz": 32, "l": 15, "w": 10, "h": 2},
    "64488": {"oz": 32, "l": 15, "w": 10, "h": 2},
}
FALLBACK_PACKAGE = {"oz": 32, "l": 10, "w": 8, "h": 4}

#: A graded slab in a padded mailer: whole pounds only, per Kiley.
GRADED_PACKAGE = {"oz": 16, "l": 8, "w": 6, "h": 2}

#: The conditionId eBay's card categories use for "Graded", and the
#: Inventory API enum token it is repurposed onto (see listing.py).
GRADED_CONDITION_ID = "2750"
GRADED_CONDITION_ENUM = "LIKE_NEW"


def free_policy_ids(client: EbayClient) -> set[str]:
    """Fulfillment policies a non-card listing must not use.

    Free policies make the buyer pay nothing, and flat-rate ones (like the
    $5 "Standard shipping") can undercharge a heavy package. Kiley's rule is
    calculated USPS on everything except cards, so both kinds count.
    """
    free = set()
    for policy in client.fulfillment_policies():
        services = [
            svc
            for option in policy.get("shippingOptions", [])
            if option.get("optionType", "DOMESTIC") == "DOMESTIC"
            for svc in option.get("shippingServices", [])
        ]
        costs = {o.get("costType") for o in policy.get("shippingOptions", [])}
        all_free = services and all(svc.get("freeShipping") for svc in services)
        if all_free or "FLAT_RATE" in costs:
            free.add(policy["fulfillmentPolicyId"])
    return free


def envelope_policy_ids(client: EbayClient) -> set[str]:
    """Fulfillment policies that ship by letter or envelope - fine for a raw
    card, never for a graded slab, which is a parcel."""
    out = set()
    for policy in client.fulfillment_policies():
        codes = [
            str(svc.get("shippingServiceCode", ""))
            for option in policy.get("shippingOptions", [])
            for svc in option.get("shippingServices", [])
        ]
        if any("envelope" in c.lower() or "letter" in c.lower() for c in codes):
            out.add(policy["fulfillmentPolicyId"])
    return out


def is_graded(category_id: str, condition: str) -> bool:
    """A card listed in the Graded condition, by conditionId or enum token."""
    return str(category_id) in CARD_CATEGORIES and str(condition) in (
        GRADED_CONDITION_ID, GRADED_CONDITION_ENUM)


def package_ok(package: dict[str, Any] | None) -> bool:
    """A weight above zero and all three dimensions above zero."""
    if not package:
        return False
    weight = (package.get("weight") or {}).get("value") or 0
    dims = package.get("dimensions") or {}
    return float(weight) > 0 and all(float(dims.get(k) or 0) > 0 for k in ("length", "width", "height"))


def problems(category_id: str, fulfillment_policy_id: str, package: dict | None,
             free_ids: set[str], graded: bool = False,
             envelope_ids: set[str] | None = None,
             allow_free: bool = False) -> list[str]:
    """What is wrong with this listing's shipping, if anything."""
    out = []
    is_card = str(category_id) in CARD_CATEGORIES
    if graded:
        if fulfillment_policy_id in free_ids:
            out.append("graded card on a free or flat-rate shipping policy (must be calculated USPS)")
        elif envelope_ids and fulfillment_policy_id in envelope_ids:
            out.append("graded card on an envelope policy (a slab ships as a parcel)")
        if not package_ok(package):
            out.append("no package weight/size (eBay would default the label to 1 oz, 1x1x1)")
        return out
    if not is_card and not allow_free and fulfillment_policy_id in free_ids:
        out.append("non-card item on a free or flat-rate shipping policy (must be calculated USPS)")
    if not is_card and not package_ok(package):
        out.append("no package weight/size (eBay would default the label to 1 oz, 1x1x1)")
    return out


def repair_package(category_id: str, graded: bool = False) -> dict[str, Any]:
    p = GRADED_PACKAGE if graded else REPAIR_PACKAGES.get(str(category_id), FALLBACK_PACKAGE)
    return {
        "dimensions": {"length": p["l"], "width": p["w"], "height": p["h"], "unit": "INCH"},
        "weight": {"value": p["oz"], "unit": "OUNCE"},
        "packageType": "PACKAGE_THICK_ENVELOPE",
        "shippingIrregular": False,
    }


def check_offer(client: EbayClient, offer: dict[str, Any], free_ids: set[str],
                envelope_ids: set[str] | None = None) -> list[str]:
    """Problems with an Inventory API offer and its inventory item."""
    item = client.get_inventory_item(offer["sku"])
    category = offer.get("categoryId", "")
    return problems(
        category,
        (offer.get("listingPolicies") or {}).get("fulfillmentPolicyId", ""),
        item.get("packageWeightAndSize"),
        free_ids,
        graded=is_graded(category, item.get("condition", "")),
        envelope_ids=envelope_ids,
        allow_free=approved_free(offer.get("sku", ""), offer.get("listingId", "")),
    )


def repair_inventory_listing(client: EbayClient, sku: str, category_id: str,
                             fix_policy: bool) -> None:
    """Give an Inventory API listing a package and, if needed, buyer-paid shipping."""
    item = client.get_inventory_item(sku)
    for key in ("sku", "locale", "groupIds", "inventoryItemGroupKeys"):
        item.pop(key, None)
    graded = is_graded(category_id, item.get("condition", ""))
    if graded:
        item["packageWeightAndSize"] = repair_package(category_id, graded=True)
    elif not package_ok(item.get("packageWeightAndSize")):
        item["packageWeightAndSize"] = repair_package(category_id)
    else:
        item["packageWeightAndSize"].setdefault("packageType", "PACKAGE_THICK_ENVELOPE")
    client.upsert_inventory_item(sku, item)
    for offer in client.offers_for_sku(sku):
        body = {k: v for k, v in offer.items() if k not in ("offerId", "status", "listing")}
        if fix_policy or graded or str(category_id) not in CARD_CATEGORIES:
            body.setdefault("listingPolicies", {})["fulfillmentPolicyId"] = BUYER_PAID_POLICY
        try:
            client.update_offer(offer["offerId"], body)
        except Exception as exc:  # noqa: BLE001 - eBay refuses price fields during a sale
            if "25019" not in str(exc):
                raise
            body.pop("pricingSummary", None)
            client.update_offer(offer["offerId"], body)
