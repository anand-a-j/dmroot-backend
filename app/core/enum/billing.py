from enum import StrEnum


class FeatureType(StrEnum):
    BOOLEAN = "boolean"
    STATIC_LIMIT = "static_limit"
    METERED = "metered"


class FeatureResetInterval(StrEnum):
    BILLING_CYCLE = "billing_cycle"


class BillingInterval(StrEnum):
    MONTHLY = "monthly"
    YEARLY = "yearly"
    CUSTOM = "custom"


class Currency(StrEnum):
    INR = "INR"
    USD = "USD"


class PaymentProviderType(StrEnum):
    MANUAL = "manual"
    MOCK = "mock"
    RAZORPAY = "razorpay"
    DODO = "dodo"
    PADDLE = "paddle"
    STRIPE = "stripe"


class SubscriptionStatus(StrEnum):
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    CANCELED = "canceled"
    EXPIRED = "expired"


CURRENT_SUBSCRIPTION_STATUSES: frozenset[str] = frozenset(
    {
        SubscriptionStatus.TRIALING.value,
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.PAST_DUE.value,
    }
)


class OverrideType(StrEnum):
    SET = "set"
    ADD = "add"


class OverrideSourceType(StrEnum):
    ADMIN = "admin"
    TOPUP = "topup"
    PROMOTION = "promotion"
    SYSTEM = "system"


class UsageEventStatus(StrEnum):
    RESERVED = "reserved"
    COMMITTED = "committed"
    RELEASED = "released"


class BillingWebhookStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"


class TopupPurchaseStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    REFUNDED = "refunded"


class BillingEventType(StrEnum):
    SUBSCRIPTION_ACTIVATED = "subscription.activated"
    SUBSCRIPTION_RENEWED = "subscription.renewed"
    SUBSCRIPTION_PAST_DUE = "subscription.past_due"
    SUBSCRIPTION_HALTED = "subscription.halted"
    SUBSCRIPTION_CANCELED = "subscription.canceled"
    TOPUP_PAID = "topup.paid"
    TOPUP_REFUNDED = "topup.refunded"
