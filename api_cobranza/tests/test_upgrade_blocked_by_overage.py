from datetime import datetime, timezone, date
from unittest.mock import patch, MagicMock

from sqlmodel import Session

from tests.conftest import test_engine
from app.models.plan import Plan
from app.models.subscription import Subscription


CHANGE_PLAN_URL = "/api/pagos/subscriptions/change-plan"
PREVIEW_URL = "/api/pagos/subscriptions/preview-plan-change"


def _seed_sub(current_code="CFDI_PRO", current_price="price_pro", current_price_value=50):
    with Session(test_engine) as db:
        pro = Plan(
            code="CFDI_PRO", name="PRO", price=50, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_pro", stripe_product_id="prod_pro",
            is_active=True,
        )
        ent = Plan(
            code="CFDI_ENTERPRISE", name="ENTERPRISE", price=500, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_ent", stripe_product_id="prod_ent",
            is_active=True,
        )
        basic = Plan(
            code="CFDI_BASIC", name="BASIC", price=20, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_basic", stripe_product_id="prod_basic",
            is_active=True,
        )
        db.add(pro); db.add(ent); db.add(basic)
        db.commit(); db.refresh(pro); db.refresh(ent); db.refresh(basic)

        plan_id = {"CFDI_PRO": pro.id, "CFDI_ENTERPRISE": ent.id, "CFDI_BASIC": basic.id}[current_code]
        sub = Subscription(
            user_id=1, plan_id=plan_id, status="active", provider="stripe",
            stripe_subscription_id="sub_stripe_1",
            stripe_schedule_id=None, cancel_at_period_end=False,
            end_date=date(2026, 9, 1),
        )
        db.add(sub); db.commit(); db.refresh(sub)
        return {"sub_id": sub.id, "pro_id": pro.id, "ent_id": ent.id, "basic_id": basic.id}


def _stripe_sub():
    sub = {
        "id": "sub_stripe_1",
        "status": "active",
        "customer": "cus_1",
        "currency": "mxn",
        "items": {
            "data": [{
                "id": "si_1",
                "current_period_start": 1767225600,
                "current_period_end": int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp()),
                "price": {"id": "price_pro"},
            }],
        },
    }
    # preview-plan-change usa acceso por atributo para customer
    class StripeSub(dict):
        pass
    obj = StripeSub(sub)
    obj.customer = "cus_1"
    return obj


class TestUpgradeBlockedByOverage:
    def test_preview_upgrade_blocked_when_pending_overage(self, client, auth_headers):
        _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.Invoice.create_preview") as mock_preview:
            mock_retrieve.return_value = _stripe_sub()
            mock_block.return_value = (True, {
                "blocked": True,
                "code": "CFDI_UPGRADE_BLOCKED_BY_OVERAGE",
                "overage_quantity": 25,
                "pending_billing_quantity": 25,
                "overage_amount": "50.00",
                "period_end": "2026-09-01",
                "status": "pending",
            }, None)

            resp = client.post(
                PREVIEW_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_ENTERPRISE"},
                headers=auth_headers,
            )

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "CFDI_UPGRADE_BLOCKED_BY_OVERAGE"
        assert detail["overage_quantity"] == 25
        mock_preview.assert_not_called()

    def test_change_plan_upgrade_blocked_direct_post(self, client, auth_headers):
        ids = _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.Subscription.modify") as mock_modify:
            mock_retrieve.return_value = _stripe_sub()
            mock_block.return_value = (True, {
                "blocked": True,
                "overage_quantity": 25,
                "pending_billing_quantity": 25,
                "overage_amount": "50.00",
                "period_end": "2026-09-01",
                "status": "reported",
            }, None)

            resp = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_ENTERPRISE"},
                headers=auth_headers,
            )

        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "CFDI_UPGRADE_BLOCKED_BY_OVERAGE"
        mock_modify.assert_not_called()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]

    def test_upgrade_allowed_when_no_overage(self, client, auth_headers):
        ids = _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.Invoice.create_preview") as mock_preview:
            mock_retrieve.return_value = _stripe_sub()
            mock_block.return_value = (False, {"blocked": False}, None)
            line = MagicMock()
            line.description = "Prorrateo"
            line.amount = 1000
            line.parent.subscription_item_details.proration = True
            preview = MagicMock()
            preview.amount_due = 1000
            preview.total = 1000
            preview.currency = "mxn"
            preview.lines.data = [line]
            mock_preview.return_value = preview

            resp = client.post(
                PREVIEW_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_ENTERPRISE"},
                headers=auth_headers,
            )

        assert resp.status_code == 200
        assert resp.json()["change_type"] == "upgrade"
        mock_preview.assert_called_once()

    def test_downgrade_with_overage_not_blocked(self, client, auth_headers):
        ids = _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify") as mock_modify, \
                patch("app.routers.subscriptions.notify_subscription_event") as mock_notify:
            mock_retrieve.return_value = _stripe_sub()
            mock_create.return_value = MagicMock(id="sub_sched_downgrade")
            # If called, this would break; downgrade must not consult/block.
            mock_block.side_effect = AssertionError("no debe consultar bloqueo en downgrade")

            resp = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["type"] == "downgrade"
        mock_block.assert_not_called()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id == "sub_sched_downgrade"
        mock_notify.assert_called_once()


    def test_preview_upgrade_blocked_when_reported_overage(self, client, auth_headers):
        _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.Invoice.create_preview") as mock_preview:
            mock_retrieve.return_value = _stripe_sub()
            mock_block.return_value = (True, {
                "blocked": True,
                "code": "CFDI_UPGRADE_BLOCKED_BY_OVERAGE",
                "overage_quantity": 25,
                "pending_billing_quantity": 25,
                "reported_quantity": 25,
                "billed_quantity": 0,
                "overage_amount": "50.00",
                "period_end": "2026-09-01",
                "status": "reported",
            }, None)

            resp = client.post(
                PREVIEW_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_ENTERPRISE"},
                headers=auth_headers,
            )

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "CFDI_UPGRADE_BLOCKED_BY_OVERAGE"
        assert detail["status"] == "reported"
        mock_preview.assert_not_called()

    def test_change_plan_upgrade_allowed_when_no_overage(self, client, auth_headers):
        ids = _seed_sub("CFDI_PRO")
        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("app.routers.subscriptions.check_main_app_upgrade_overage_block") as mock_block, \
                patch("stripe.Subscription.modify") as mock_modify:
            mock_retrieve.return_value = _stripe_sub()
            mock_block.return_value = (False, {"blocked": False}, None)
            mock_modify.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "latest_invoice": {"id": "in_1", "payment_intent": {"status": "succeeded"}},
            }

            resp = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_ENTERPRISE"},
                headers=auth_headers,
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["type"] == "upgrade"
        mock_modify.assert_called_once()
