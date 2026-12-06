import pytest
from handler import execute_action, handle_webhook

def test_calculate_federal_withholdings_primary_sample():
    payload = {
        "service_amount": 12000.0,
        "iss_rate": 0.03,
        "irrf_applicable": True,
        "csll_rate": 0.012,
        "pis_rate": 0.0065,
        "cofins_rate": 0.03,
        "city_code": "4205407",
        "service_code": "1001",
        "client_cnpj": "12.345.678/0001-90"
    }
    tenant_ctx = {}
    result = execute_action("calculate_federal_withholdings", payload, tenant_ctx)
    assert result["status"] == "calculated"
    assert result["gross_amount"] == 12000.0
    breakdown = result["breakdown"]
    # ISS: 12000 * 0.03 = 360.00
    assert abs(breakdown["ISS"] - 360.00) < 1e-2
    # IRRF: 12000 * 0.015 = 180.00
    assert abs(breakdown["IRRF"] - 180.00) < 1e-2
    # CSLL: 12000 * 0.012 = 144.00
    assert abs(breakdown["CSLL"] - 144.00) < 1e-2
    # PIS: 12000 * 0.0065 = 78.00
    assert abs(breakdown["PIS"] - 78.00) < 1e-2
    # COFINS: 12000 * 0.03 = 360.00
    assert abs(breakdown["COFINS"] - 360.00) < 1e-2
    total_retained = 360.00 + 180.00 + 144.00 + 78.00 + 360.00
    assert abs(result["total_retained"] - total_retained) < 1e-2
    net_amount = 12000.0 - total_retained
    assert abs(result["net_amount"] - net_amount) < 1e-2

def test_emit_nfse_with_retention_and_reconcile_retention_payout_edge_cases():
    # Edge case: high value, non-integer, CNPJ with valid checksum, no IRRF
    payload = {
        "service_amount": 999999.99,
        "city_code": "3550308",
        "service_code": "1234",
        "iss_rate": 0.05,
        "irrf_applicable": False,
        "csll_rate": 0.02,
        "pis_rate": 0.01,
        "cofins_rate": 0.04,
        "client_cnpj": "11222333000181"  # Valid CNPJ
    }
    tenant_ctx = {}
    result = execute_action("emit_nfse_with_retention", payload, tenant_ctx)
    assert result["status"] == "offline"
    assert result["nfse_emitted"] is False
    nfse_data = result["nfse_data"]
    assert nfse_data["serviceAmount"] == 999999.99
    assert nfse_data["cityCode"] == "3550308"
    assert nfse_data["serviceCode"] == "1234"
    assert nfse_data["clientCnpj"] == "11222333000181"
    # IRRF should be 0.00
    assert abs(nfse_data["retentions"]["IRRF"] - 0.00) < 1e-2

    # Edge case: reconcile payout, payment overdue by 10 days, check multa and juros
    payload2 = {
        "service_amount": 5000.00,
        "total_retained": 500.00,
        "due_date": "2023-01-01",
        "payment_date": "2023-01-11"
    }
    result2 = execute_action("reconcile_retention_payout", payload2, tenant_ctx)
    assert result2["reconciled"] is True
    assert result2["days_overdue"] == 10
    # Multa: 2% of 5000 = 100.00
    assert abs(result2["multa"] - 100.00) < 1e-2
    # Juros: 1% monthly pro-rata for 10 days
    # juros = 5000 * ((1+0.01)^(10/30) - 1)
    from decimal import Decimal, ROUND_HALF_UP, Context
    ctx = Context(prec=10, rounding=ROUND_HALF_UP)
    amt = Decimal("5000.00")
    monthly_rate = Decimal("0.01")
    days = Decimal("10") / Decimal("30")
    factor = (Decimal("1.0") + monthly_rate) ** days
    juros_expected = (amt * factor - amt).quantize(Decimal("0.01"), context=ctx)
    assert abs(result2["juros"] - float(juros_expected)) < 1e-2
    # Final payout: 5000 - 500 + multa + juros
    expected_payout = float((amt - Decimal("500.00") + Decimal("100.00") + juros_expected).quantize(Decimal("0.01"), context=ctx))
    assert abs(result2["final_payout"] - expected_payout) < 1e-2
    assert result2["status"] == "reconciled"

def test_handle_webhook_invoice_payment_failed():
    # Simulate asaas webhook for payment overdue
    payload = {
        "value": 2000.0,
        "dueDate": "2023-06-01",
        "paymentDate": "2023-06-10",
        "totalRetained": 200.0
    }
    tenant_ctx = {}
    result = handle_webhook("invoice.payment_failed", payload, tenant_ctx)
    assert result["handled"] is True
    assert result["event_type"] == "invoice.payment_failed"
    assert result["reconciled"] is True
    assert result["days_overdue"] == 9
    # Multa: 2% of 2000 = 40.00
    assert abs(result["multa"] - 40.00) < 1e-2
    # Juros: 1% monthly pro-rata for 9 days
    from decimal import Decimal, ROUND_HALF_UP, Context
    ctx = Context(prec=10, rounding=ROUND_HALF_UP)
    amt = Decimal("2000.00")
    monthly_rate = Decimal("0.01")
    days = Decimal("9") / Decimal("30")
    factor = (Decimal("1.0") + monthly_rate) ** days
    juros_expected = (amt * factor - amt).quantize(Decimal("0.01"), context=ctx)
    assert abs(result["juros"] - float(juros_expected)) < 1e-2
    # Final payout
    expected_payout = float((amt - Decimal("200.00") + Decimal("40.00") + juros_expected).quantize(Decimal("0.01"), context=ctx))
    assert abs(result["final_payout"] - expected_payout) < 1e-2

def test_boundary_and_invalid_inputs():
    tenant_ctx = {}
    # Zero amounts
    payload = {
        "service_amount": 0.0,
        "iss_rate": 0.0,
        "irrf_applicable": False,
        "csll_rate": 0.0,
        "pis_rate": 0.0,
        "cofins_rate": 0.0,
        "city_code": "0000000",
        "service_code": "0000",
        "client_cnpj": "00000000000000"
    }
    result = execute_action("calculate_federal_withholdings", payload, tenant_ctx)
    assert result["gross_amount"] == 0.0
    for v in result["breakdown"].values():
        assert v == 0.0
    assert result["total_retained"] == 0.0
    assert result["net_amount"] == 0.0

    # Invalid CNPJ in emit_nfse_with_retention
    payload2 = payload.copy()
    payload2["service_amount"] = 1000.0
    payload2["iss_rate"] = 0.03
    payload2["csll_rate"] = 0.012
    payload2["pis_rate"] = 0.0065
    payload2["cofins_rate"] = 0.03
    payload2["client_cnpj"] = "12345678000100"  # Invalid CNPJ
    with pytest.raises(ValueError) as excinfo:
        execute_action("emit_nfse_with_retention", payload2, tenant_ctx)
    assert "Invalid client_cnpj" in str(excinfo.value)

    # Unknown action
    result2 = execute_action("unknown_action", {}, tenant_ctx)
    assert result2["status"] == "unknown_action"
    assert "Unknown action" in result2["error"]

    # handle_webhook with unhandled event
    result3 = handle_webhook("random.event", {}, tenant_ctx)
    assert result3["handled"] is False
    assert "info" in result3
    assert "not handled" in result3["info"]

    # reconcile_retention_payout with payment before due date (negative overdue)
    payload3 = {
        "service_amount": 1000.0,
        "total_retained": 100.0,
        "due_date": "2023-07-10",
        "payment_date": "2023-07-01"
    }
    result4 = execute_action("reconcile_retention_payout", payload3, tenant_ctx)
    assert result4["days_overdue"] == -9
    assert result4["multa"] == 0.0
    assert result4["juros"] == 0.0
    assert abs(result4["final_payout"] - 900.0) < 1e-2