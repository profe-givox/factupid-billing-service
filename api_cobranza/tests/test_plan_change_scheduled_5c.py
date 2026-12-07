"""Tests del ajuste UI 5C: notificación de downgrade programado.

Cubre:
  I1. El downgrade crea schedule, guarda stripe_schedule_id y notifica
      subscription_plan_change_scheduled con plan destino y fecha efectiva.
  I2. El payload incluye billing_code actual, subscription_id y plan_id actual.
  I3. Si no se resuelve billing_code no se notifica (no rompe el flujo).
  I4. Webhook downgrade aplicado: libera el schedule, limpia local y notifica
      subscription_plan_changed con el billing_code del nuevo plan.
  I5. Webhook con cambio aún no aplicado: mantiene plan y schedule, no notifica
      plan_changed.
"""

from unittest.mock import patch, MagicMock
from datetime import datetime, timezone, date

import pytest
from sqlmodel import Session

from tests.conftest import test_engine
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.routers.webhooks import handle_subscription_updated

CHANGE_PLAN_URL = "/api/pagos/subscriptions/change-plan"


def _seed_two_plans():
    """Crea planes ENTERPRISE (actual) y PRO (destino) con suscripción activa."""
    with Session(test_engine) as db:
        pro = Plan(
            code="CFDI_PRO", name="PRO", price=50, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_pro_test", stripe_product_id="prod_pro_test",
            is_active=True,
        )
        ent = Plan(
            code="CFDI_ENTERPRISE", name="ENTERPRISE", price=500, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_ent_test", stripe_product_id="prod_ent_test",
            is_active=True,
        )
        db.add(pro)
        db.add(ent)
        db.commit()
        db.refresh(pro)
        db.refresh(ent)

        sub = Subscription(
            user_id=1, plan_id=ent.id, status="active", provider="stripe",
            stripe_subscription_id="sub_stripe_1",
            stripe_schedule_id=None, cancel_at_period_end=False,
            end_date=date(2026, 9, 1),
        )
        db.add(sub)
        db.commit()
        db.refresh(sub)
        return {"sub_id": sub.id, "pro_id": pro.id, "ent_id": ent.id}


def _seed_basic_plan():
    with Session(test_engine) as db:
        basic = Plan(
            code="CFDI_BASIC", name="BASIC", price=20, currency="MXN",
            interval="month", billing_type="subscription",
            stripe_price_id="price_basic_test", stripe_product_id="prod_basic_test",
            is_active=True,
        )
        db.add(basic)
        db.commit()
        db.refresh(basic)
        return basic.id


class TestChangePlanDowngradeNotificaScheduled:
    """I1-I3: change_plan (downgrade) notifica el cambio programado."""

    def _stripe_sub_dict(self, current_period_end):
        return {
            "id": "sub_stripe_1",
            "status": "active",
            "items": {
                "data": [{
                    "id": "si_1",
                    "current_period_start": 1767225600,
                    "current_period_end": current_period_end,
                }],
            },
        }

    def _downgrade(self, client, auth_headers, current_period_end=None):
        if current_period_end is None:
            current_period_end = int(
                datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp()
            )
        schedule = MagicMock()
        schedule.configure_mock(id="sub_sched_1")

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify") as mock_modify, \
                patch("app.routers.subscriptions.notify_subscription_event") as mock_notify:
            mock_retrieve.return_value = self._stripe_sub_dict(current_period_end)
            mock_create.return_value = schedule

            response = self._call(client, auth_headers)
            return response, mock_notify, mock_create

    def _call(self, client, auth_headers):
        return client.post(
            CHANGE_PLAN_URL,
            params={"user_id": 1, "new_plan_code": "CFDI_PRO"},
            headers=auth_headers,
        )

    def test_downgrade_guarda_schedule_y_notifica_destino(self, client, auth_headers):
        ids = _seed_two_plans()
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())

        response, mock_notify, mock_create = self._downgrade(client, auth_headers, current_period_end)

        assert response.status_code == 200
        body = response.json()
        assert body["type"] == "downgrade"
        assert body["effective_date"] == current_period_end

        # Schedule guardado localmente; el plan actual NO cambia todavía
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.stripe_schedule_id == "sub_sched_1"
            assert sub.plan_id == ids["ent_id"]

        create_kwargs = mock_create.call_args[1]
        assert create_kwargs["from_subscription"] == "sub_stripe_1"
        assert "end_behavior" not in create_kwargs, (
            "Stripe rechaza end_behavior cuando se usa from_subscription"
        )

        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args[1]
        assert kwargs["event_type"] == "subscription_plan_change_scheduled"

        payload = kwargs["full_payload"]
        assert payload["scheduled_billing_code"] == "CFDI_PRO"
        assert payload["scheduled_plan_id"] == ids["pro_id"]
        assert payload["effective_date"] == "2026-09-01"
        assert payload["change_type"] == "downgrade"

    def test_payload_incluye_suscripcion_y_plan_actual(self, client, auth_headers):
        ids = _seed_two_plans()

        response, mock_notify, mock_create = self._downgrade(client, auth_headers)

        assert response.status_code == 200
        kwargs = mock_notify.call_args[1]
        assert kwargs["billing_code"] == "CFDI_ENTERPRISE"
        assert kwargs["subscription_id"] == ids["sub_id"]
        assert kwargs["plan_id"] == ids["ent_id"]
        assert kwargs["user_id"] == 1
        assert kwargs["stripe_subscription_id"] == "sub_stripe_1"

    def test_sin_billing_code_no_notifica_pero_no_falla(self, client, auth_headers):
        ids = _seed_two_plans()
        # Plan sin code: no se resuelve billing_code
        with Session(test_engine) as db:
            sin_code = Plan(
                code="", name="SIN_CODE", price=500, currency="MXN",
                interval="month", billing_type="subscription",
                stripe_price_id="price_sin_code", stripe_product_id="prod_sin_code",
                is_active=True,
            )
            db.add(sin_code)
            db.commit()
            db.refresh(sin_code)

            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = sin_code.id
            db.add(sub)
            db.commit()

        response, mock_notify, mock_create = self._downgrade(client, auth_headers)

        assert response.status_code == 200
        assert response.json()["type"] == "downgrade"
        mock_notify.assert_not_called()


class TestWebhookDowngradeAplicado:
    """I4-I5: customer.subscription.updated con schedule (CASO 2)."""

    @pytest.fixture(autouse=True)
    def _patch_engine(self):
        with patch("app.routers.webhooks.engine", test_engine):
            yield

    def _update_data(
        self,
        price_id="price_ent_test",
        status="active",
        schedule=None,
        period_start=None,
        period_end=None,
    ):
        item = {"price": {"id": price_id}}
        if period_start is not None:
            item["current_period_start"] = period_start
        if period_end is not None:
            item["current_period_end"] = period_end
        data = {
            "id": "sub_stripe_1",
            "status": status,
            "customer": "cus_123",
            "cancel_at_period_end": False,
            "items": {"data": [item]},
        }
        if schedule is not None:
            data["schedule"] = schedule
        return data

    def test_downgrade_aplicado_libera_y_notifica_plan_changed(self):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.stripe_schedule_id = "sub_sched_1"
            db.add(sub)
            db.commit()

        with patch("app.routers.webhooks.notify_subscription_event") as mock_notify, \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (True, "released", None)
            handle_subscription_updated(self._update_data(price_id="price_pro_test"))

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id is None
            assert sub.status == "active"

        mock_release.assert_called_once_with(stripe_schedule_id="sub_sched_1")
        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args[1]
        assert kwargs["event_type"] == "subscription_plan_changed"
        assert kwargs["billing_code"] == "CFDI_PRO"
        assert kwargs["plan_id"] == ids["pro_id"]

    def test_cambio_no_aplicado_mantiene_plan_y_schedule(self):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.stripe_schedule_id = "sub_sched_1"
            db.add(sub)
            db.commit()

        # Stripe sigue reportando el plan ENTERPRISE (fase actual del schedule)
        with patch("app.routers.webhooks.notify_subscription_event") as mock_notify:
            handle_subscription_updated(self._update_data(price_id="price_ent_test"))

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["ent_id"]
            assert sub.stripe_schedule_id == "sub_sched_1"

        mock_notify.assert_not_called()

    def test_downgrade_aplicado_sin_id_local_usa_schedule_del_evento(self):
        """Bug histórico: si se perdió stripe_schedule_id local, limpiar igual."""
        ids = _seed_two_plans()
        period_start = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        period_end = int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp())

        with patch("app.routers.webhooks.notify_subscription_event") as mock_notify, \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (True, "released", None)
            handle_subscription_updated(
                self._update_data(
                    price_id="price_pro_test",
                    schedule="sub_sched_live",
                    period_start=period_start,
                    period_end=period_end,
                )
            )

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id is None
            assert sub.start_date == date(2026, 9, 1)
            assert sub.end_date == date(2026, 10, 1)

        mock_release.assert_called_once_with(stripe_schedule_id="sub_sched_live")
        kwargs = mock_notify.call_args[1]
        assert kwargs["event_type"] == "subscription_plan_changed"
        assert kwargs["period_start"] == date(2026, 9, 1)
        assert kwargs["period_end"] == date(2026, 10, 1)

    def test_downgrade_aplicado_si_release_falla_conserva_schedule_local(self):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.stripe_schedule_id = "sub_sched_1"
            db.add(sub)
            db.commit()

        with patch("app.routers.webhooks.notify_subscription_event") as mock_notify, \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (False, "active", "stripe timeout")
            handle_subscription_updated(self._update_data(price_id="price_pro_test"))

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id == "sub_sched_1"

        mock_notify.assert_called_once()

    def test_upgrade_inmediato_actualiza_periodo_desde_stripe(self):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            db.add(sub)
            db.commit()
        with Session(test_engine) as db:
            basic = Plan(
                code="CFDI_BASIC", name="BASIC", price=20, currency="MXN",
                interval="month", billing_type="subscription",
                stripe_price_id="price_basic_test", stripe_product_id="prod_basic_test",
                is_active=True,
            )
            db.add(basic)
            db.commit()
            db.refresh(basic)
            basic_id = basic.id

        period_start = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        period_end = int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp())
        with patch("app.routers.webhooks.notify_subscription_event") as mock_notify:
            handle_subscription_updated(
                self._update_data(
                    price_id="price_basic_test",
                    period_start=period_start,
                    period_end=period_end,
                )
            )

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == basic_id
            assert sub.start_date == date(2026, 9, 1)
            assert sub.end_date == date(2026, 10, 1)
        kwargs = mock_notify.call_args[1]
        assert kwargs["period_start"] == date(2026, 9, 1)
        assert kwargs["period_end"] == date(2026, 10, 1)

    def test_pro_a_basic_tras_limpieza_crea_schedule_sin_end_behavior(
        self, client, auth_headers
    ):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            basic = Plan(
                code="CFDI_BASIC", name="BASIC", price=20, currency="MXN",
                interval="month", billing_type="subscription",
                stripe_price_id="price_basic_test", stripe_product_id="prod_basic_test",
                is_active=True,
            )
            db.add(basic)
            db.commit()
            db.refresh(basic)
            basic_id = basic.id

            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            sub.stripe_schedule_id = None
            db.add(sub)
            db.commit()

        schedule = MagicMock()
        schedule.configure_mock(id="sub_sched_basic")
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify") as mock_modify, \
                patch("app.routers.subscriptions.notify_subscription_event") as mock_notify:
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "items": {
                    "data": [{
                        "id": "si_1",
                        "current_period_start": 1767225600,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_create.return_value = schedule
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert response.status_code == 200
        assert response.json()["type"] == "downgrade"
        create_kwargs = mock_create.call_args[1]
        assert create_kwargs["from_subscription"] == "sub_stripe_1"
        assert "end_behavior" not in create_kwargs
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id == "sub_sched_basic"
        payload = mock_notify.call_args[1]["full_payload"]
        assert payload["scheduled_billing_code"] == "CFDI_BASIC"
        assert payload["scheduled_plan_id"] == basic_id

    def test_evento_de_fase_reintenta_release_con_plan_ya_sincronizado(self):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            sub.stripe_schedule_id = "sub_sched_1"
            db.add(sub)
            db.commit()

        data = self._update_data(
            price_id="price_pro_test",
            schedule="sub_sched_1",
        )
        event = {
            "id": "evt_phase_transition",
            "created": 1796424037,
            "data": {
                "object": data,
                "previous_attributes": {
                    "items": {"data": [{"price": {"id": "price_ent_test"}}]},
                },
            },
        }

        with patch("app.routers.webhooks.notify_subscription_event"), \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (True, "released", None)
            handle_subscription_updated(data, event)

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id is None

        mock_release.assert_called_once_with(stripe_schedule_id="sub_sched_1")

    @pytest.mark.parametrize("terminal_status", ["released", "completed", "canceled"])
    def test_schedule_terminal_en_webhook_limpia_sin_release(self, terminal_status):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.stripe_schedule_id = "sub_sched_terminal"
            db.add(sub)
            db.commit()

        with patch("app.routers.webhooks.notify_subscription_event"), \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (False, terminal_status, None)
            handle_subscription_updated(
                self._update_data(price_id="price_pro_test")
            )

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id is None

        mock_release.assert_called_once_with(stripe_schedule_id="sub_sched_terminal")

    def test_secuencia_enterprise_pro_basic_completa(
        self, client, auth_headers
    ):
        ids = _seed_two_plans()
        with Session(test_engine) as db:
            basic = Plan(
                code="CFDI_BASIC", name="BASIC", price=20, currency="MXN",
                interval="month", billing_type="subscription",
                stripe_price_id="price_basic_test", stripe_product_id="prod_basic_test",
                is_active=True,
            )
            db.add(basic)
            db.commit()
            db.refresh(basic)

            sub = db.get(Subscription, ids["sub_id"])
            sub.stripe_schedule_id = "sub_sched_enterprise_pro"
            db.add(sub)
            db.commit()

        data = self._update_data(
            price_id="price_pro_test",
            schedule="sub_sched_enterprise_pro",
        )
        event = {
            "id": "evt_enterprise_to_pro",
            "created": 1796424037,
            "data": {
                "object": data,
                "previous_attributes": {
                    "items": {"data": [{"price": {"id": "price_ent_test"}}]},
                },
            },
        }
        with patch("app.routers.webhooks.notify_subscription_event"), \
                patch("app.routers.webhooks.release_stripe_schedule_if_possible") as mock_release:
            mock_release.return_value = (True, "released", None)
            handle_subscription_updated(data, event)

        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.plan_id == ids["pro_id"]
            assert sub.stripe_schedule_id is None

        schedule = MagicMock()
        schedule.configure_mock(id="sub_sched_pro_basic")
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify"), \
                patch("app.routers.subscriptions.notify_subscription_event"):
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "schedule": None,
                "items": {
                    "data": [{
                        "id": "si_1",
                        "price": {"id": "price_pro_test"},
                        "current_period_start": 1767225600,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_create.return_value = schedule
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert response.status_code == 200
        assert response.json()["type"] == "downgrade"
        mock_create.assert_called_once_with(from_subscription="sub_stripe_1")
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.stripe_schedule_id == "sub_sched_pro_basic"

    def test_preflight_libera_schedule_aplicado_antes_de_crear(
        self, client, auth_headers
    ):
        ids = _seed_two_plans()
        _seed_basic_plan()
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            sub.stripe_schedule_id = "sub_sched_applied"
            db.add(sub)
            db.commit()

        schedule = MagicMock()
        schedule.configure_mock(id="sub_sched_basic")
        applied_schedule = MagicMock()
        applied_schedule.configure_mock(**{
            "get.side_effect": lambda key, default=None: {
                "status": "active",
                "current_phase": {"start_date": 1799091910},
                "phases": [
                    {
                        "start_date": 1796413510,
                        "end_date": 1799091910,
                        "items": [{"price": {"id": "price_ent_test"}}],
                    },
                    {
                        "start_date": 1799091910,
                        "end_date": None,
                        "items": [{"price": {"id": "price_pro_test"}}],
                    },
                ],
            }.get(key, default),
        })

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.retrieve") as mock_sched_retrieve, \
                patch("app.routers.subscriptions.release_stripe_schedule_if_possible") as mock_release, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify"), \
                patch("app.routers.subscriptions.notify_subscription_event"):
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "schedule": "sub_sched_applied",
                "items": {
                    "data": [{
                        "id": "si_1",
                        "price": {"id": "price_pro_test"},
                        "current_period_start": 1799091910,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_sched_retrieve.return_value = applied_schedule
            mock_release.return_value = (True, "active", None)
            mock_create.return_value = schedule
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert response.status_code == 200
        mock_release.assert_called_once_with(
            stripe_schedule_id="sub_sched_applied"
        )
        mock_create.assert_called_once_with(from_subscription="sub_stripe_1")
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.stripe_schedule_id == "sub_sched_basic"

    def test_preflight_no_libera_schedule_con_cambio_pendiente(
        self, client, auth_headers
    ):
        _seed_two_plans()
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        pending_schedule = MagicMock()
        pending_schedule.configure_mock(**{
            "get.side_effect": lambda key, default=None: {
                "status": "active",
                "current_phase": {"start_date": 1796413510},
                "phases": [
                    {
                        "start_date": 1796413510,
                        "end_date": 1799091910,
                        "items": [{"price": {"id": "price_ent_test"}}],
                    },
                    {
                        "start_date": 1799091910,
                        "end_date": None,
                        "items": [{"price": {"id": "price_pro_test"}}],
                    },
                ],
            }.get(key, default),
        })

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.retrieve") as mock_sched_retrieve, \
                patch("app.routers.subscriptions.release_stripe_schedule_if_possible") as mock_release, \
                patch("stripe.SubscriptionSchedule.create") as mock_create:
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "schedule": "sub_sched_pending",
                "items": {
                    "data": [{
                        "id": "si_1",
                        "price": {"id": "price_ent_test"},
                        "current_period_start": 1796413510,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_sched_retrieve.return_value = pending_schedule
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_PRO"},
                headers=auth_headers,
            )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "PLAN_CHANGE_ALREADY_SCHEDULED"
        mock_release.assert_not_called()
        mock_create.assert_not_called()

    def test_preflight_no_crea_si_release_falla(self, client, auth_headers):
        ids = _seed_two_plans()
        _seed_basic_plan()
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            sub.stripe_schedule_id = "sub_sched_applied"
            db.add(sub)
            db.commit()

        applied_schedule = MagicMock()
        applied_schedule.configure_mock(**{
            "get.side_effect": lambda key, default=None: {
                "status": "active",
                "current_phase": {"start_date": 1799091910},
                "phases": [
                    {
                        "start_date": 1799091910,
                        "end_date": None,
                        "items": [{"price": {"id": "price_pro_test"}}],
                    },
                ],
            }.get(key, default),
        })

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.retrieve") as mock_sched_retrieve, \
                patch("app.routers.subscriptions.release_stripe_schedule_if_possible") as mock_release, \
                patch("stripe.SubscriptionSchedule.create") as mock_create:
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "schedule": "sub_sched_applied",
                "items": {
                    "data": [{
                        "id": "si_1",
                        "price": {"id": "price_pro_test"},
                        "current_period_start": 1799091910,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_sched_retrieve.return_value = applied_schedule
            mock_release.return_value = (False, "active", "stripe timeout")
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert response.status_code == 502
        mock_create.assert_not_called()
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.stripe_schedule_id == "sub_sched_applied"

    def test_preflight_schedule_terminal_limpia_y_crea(self, client, auth_headers):
        ids = _seed_two_plans()
        _seed_basic_plan()
        current_period_end = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            sub.plan_id = ids["pro_id"]
            sub.stripe_schedule_id = "sub_sched_released"
            db.add(sub)
            db.commit()

        schedule = MagicMock()
        schedule.configure_mock(id="sub_sched_basic")
        released_schedule = MagicMock()
        released_schedule.configure_mock(**{
            "get.side_effect": lambda key, default=None: {
                "status": "released",
            }.get(key, default),
        })

        with patch("app.routers.subscriptions.engine", test_engine), \
                patch("stripe.Subscription.retrieve") as mock_retrieve, \
                patch("stripe.SubscriptionSchedule.retrieve") as mock_sched_retrieve, \
                patch("app.routers.subscriptions.release_stripe_schedule_if_possible") as mock_release, \
                patch("stripe.SubscriptionSchedule.create") as mock_create, \
                patch("stripe.SubscriptionSchedule.modify"), \
                patch("app.routers.subscriptions.notify_subscription_event"):
            mock_retrieve.return_value = {
                "id": "sub_stripe_1",
                "status": "active",
                "schedule": "sub_sched_released",
                "items": {
                    "data": [{
                        "id": "si_1",
                        "price": {"id": "price_pro_test"},
                        "current_period_start": 1799091910,
                        "current_period_end": current_period_end,
                    }],
                },
            }
            mock_sched_retrieve.return_value = released_schedule
            mock_create.return_value = schedule
            response = client.post(
                CHANGE_PLAN_URL,
                params={"user_id": 1, "new_plan_code": "CFDI_BASIC"},
                headers=auth_headers,
            )

        assert response.status_code == 200
        mock_release.assert_not_called()
        mock_create.assert_called_once_with(from_subscription="sub_stripe_1")
        with Session(test_engine) as db:
            sub = db.get(Subscription, ids["sub_id"])
            assert sub.stripe_schedule_id == "sub_sched_basic"
