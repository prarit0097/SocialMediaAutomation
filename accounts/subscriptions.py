from collections.abc import Mapping

from .models import UserProfile


def plan_config() -> dict:
    """Plan prices / labels, read live so owner-panel changes apply without a redeploy."""
    from control.runtime import get_setting

    return {
        "monthly": {
            "plan_key": "monthly",
            "title": get_setting("PLAN_MONTHLY_TITLE"),
            "profile_label": UserProfile.SUBSCRIPTION_PLAN_MONTHLY,
            "price_label": get_setting("PLAN_MONTHLY_PRICE_LABEL"),
            "amount_paise": int(get_setting("PLAN_MONTHLY_PRICE_PAISE")),
            "billing_cycle": "monthly",
            "tagline": get_setting("PLAN_MONTHLY_TAGLINE"),
        },
        "yearly": {
            "plan_key": "yearly",
            "title": get_setting("PLAN_YEARLY_TITLE"),
            "profile_label": UserProfile.SUBSCRIPTION_PLAN_YEARLY,
            "price_label": get_setting("PLAN_YEARLY_PRICE_LABEL"),
            "amount_paise": int(get_setting("PLAN_YEARLY_PRICE_PAISE")),
            "billing_cycle": "yearly",
            "tagline": get_setting("PLAN_YEARLY_TAGLINE"),
        },
    }


class _LivePlans(Mapping):
    """Dict-like view of plan_config(); every lookup reads the current settings."""

    def __getitem__(self, key):
        return plan_config()[key]

    def __iter__(self):
        return iter(("monthly", "yearly"))

    def __len__(self):
        return 2


SUBSCRIPTION_PLAN_CONFIG = _LivePlans()
