"""Realistic SaaS billing seed fixtures for the Stripe twin."""

from __future__ import annotations

import copy
from typing import Any

DEFAULT_STRIPE_SEED: dict[str, Any] = {
    "customers": [
        {
            "id": "cus_twin_alice",
            "email": "alice@acme.dev",
            "name": "Alice Rivera",
            "description": "Pro workspace owner",
            "currency": "usd",
            "balance": 0,
            "metadata": {"org": "acme", "plan": "pro"},
            "created": 1764000100,
        },
        {
            "id": "cus_twin_bob",
            "email": "bob@northwind.dev",
            "name": "Bob Chen",
            "description": "Enterprise billing contact",
            "currency": "usd",
            "balance": 0,
            "metadata": {"org": "northwind", "plan": "enterprise"},
            "created": 1764000200,
        },
        {
            "id": "cus_twin_carol",
            "email": "carol@fabrikam.dev",
            "name": "Carol Patel",
            "description": "Starter trial account",
            "currency": "usd",
            "balance": 0,
            "metadata": {"org": "fabrikam", "plan": "starter"},
            "created": 1764000300,
        },
    ],
    "payment_intents": [
        {
            "id": "pi_twin_001",
            "customer": "cus_twin_alice",
            "amount": 8000,
            "amount_received": 8000,
            "currency": "usd",
            "status": "succeeded",
            "payment_method": "pm_card_visa",
            "description": "Order #42 - Pro annual upgrade",
            "latest_charge": "ch_twin_001",
            "metadata": {"order_id": "42"},
            "created": 1764001000,
        },
        {
            "id": "pi_twin_002",
            "customer": "cus_twin_bob",
            "amount": 25000,
            "amount_received": 25000,
            "currency": "usd",
            "status": "succeeded",
            "payment_method": "pm_card_mastercard",
            "description": "Invoice #108 - Enterprise seats",
            "latest_charge": "ch_twin_002",
            "metadata": {"invoice_id": "108"},
            "created": 1764002000,
        },
    ],
    "charges": [
        {
            "id": "ch_twin_001",
            "customer": "cus_twin_alice",
            "payment_intent": "pi_twin_001",
            "amount": 8000,
            "amount_refunded": 0,
            "currency": "usd",
            "status": "succeeded",
            "paid": True,
            "refunded": False,
            "description": "Order #42 - Pro annual upgrade",
            "metadata": {"order_id": "42"},
            "created": 1764001005,
        },
        {
            "id": "ch_twin_002",
            "customer": "cus_twin_bob",
            "payment_intent": "pi_twin_002",
            "amount": 25000,
            "amount_refunded": 5000,
            "currency": "usd",
            "status": "succeeded",
            "paid": True,
            "refunded": False,
            "description": "Invoice #108 - Enterprise seats",
            "metadata": {"invoice_id": "108"},
            "created": 1764002005,
        },
    ],
    "refunds": [
        {
            "id": "re_twin_001",
            "charge": "ch_twin_002",
            "payment_intent": "pi_twin_002",
            "amount": 5000,
            "currency": "usd",
            "status": "succeeded",
            "reason": "requested_by_customer",
            "metadata": {"ticket": "support-108"},
            "created": 1764003000,
        }
    ],
    "subscriptions": [
        {
            "id": "sub_twin_alice_pro",
            "customer": "cus_twin_alice",
            "status": "active",
            "price_id": "price_pro_monthly",
            "quantity": 1,
            "currency": "usd",
            "unit_amount": 4900,
            "cancel_at_period_end": False,
            "current_period_start": 1764000000,
            "current_period_end": 1766592000,
            "metadata": {"org": "acme"},
            "created": 1764000500,
        },
        {
            "id": "sub_twin_bob_ent",
            "customer": "cus_twin_bob",
            "status": "active",
            "price_id": "price_enterprise_monthly",
            "quantity": 5,
            "currency": "usd",
            "unit_amount": 5000,
            "cancel_at_period_end": False,
            "current_period_start": 1764000000,
            "current_period_end": 1766592000,
            "metadata": {"org": "northwind"},
            "created": 1764000600,
        },
    ],
    "events": [
        {
            "id": "evt_twin_seed_001",
            "type": "charge.succeeded",
            "data": {"id": "ch_twin_001", "object": "charge", "amount": 8000},
            "created": 1764001005,
        }
    ],
    "products": [
        {
            "id": "prod_twin_pro",
            "name": "Pro Plan",
            "description": "Monthly Pro workspace subscription",
            "active": True,
            "metadata": {"tier": "pro"},
            "created": 1764000010,
        },
        {
            "id": "prod_twin_enterprise",
            "name": "Enterprise Plan",
            "description": "Monthly Enterprise seats subscription",
            "active": True,
            "metadata": {"tier": "enterprise"},
            "created": 1764000020,
        },
    ],
    "prices": [
        {
            "id": "price_pro_monthly",
            "product": "prod_twin_pro",
            "currency": "usd",
            "unit_amount": 4900,
            "type": "recurring",
            "recurring_interval": "month",
            "active": True,
            "metadata": {"plan": "pro"},
            "created": 1764000030,
        },
        {
            "id": "price_enterprise_monthly",
            "product": "prod_twin_enterprise",
            "currency": "usd",
            "unit_amount": 5000,
            "type": "recurring",
            "recurring_interval": "month",
            "active": True,
            "metadata": {"plan": "enterprise"},
            "created": 1764000040,
        },
    ],
    "payment_methods": [
        {
            "id": "pm_twin_alice_visa",
            "customer": "cus_twin_alice",
            "type": "card",
            "card": {
                "brand": "visa",
                "last4": "4242",
                "exp_month": 12,
                "exp_year": 2030,
            },
            "metadata": {"label": "primary"},
            "created": 1764000150,
        }
    ],
}

_SEED_REGISTRY: dict[str, dict[str, Any]] = {
    "default": DEFAULT_STRIPE_SEED,
}


def get_stripe_seed(name: str = "default") -> dict[str, Any]:
    """Return a deep copy of a named Stripe seed fixture."""
    fixture = _SEED_REGISTRY.get(name)
    if fixture is None:
        available = ", ".join(sorted(_SEED_REGISTRY))
        raise ValueError(f"Unknown Stripe seed fixture {name!r}. Available: {available}.")
    return copy.deepcopy(fixture)


__all__ = ["DEFAULT_STRIPE_SEED", "get_stripe_seed"]
