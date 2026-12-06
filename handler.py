import math
import json
import re
import decimal
import statistics
import hashlib
import hmac
from datetime import datetime, timedelta
from urllib.parse import urlencode

try:
    import httpx
except ImportError:
    httpx = None

DECIMAL_CTX = decimal.Context(prec=10, rounding=decimal.ROUND_HALF_UP)
D = decimal.Decimal

FEDERAL_TAXES = ['ISS', 'IRRF', 'CSLL', 'PIS', 'COFINS']

def validate_cnpj(cnpj: str) -> bool:
    cnpj = re.sub(r'\D', '', cnpj)
    if len(cnpj) != 14:
        return False
    orig = cnpj
    def calc_digit(cnpj, digit):
        if digit == 1:
            weights = [5,4,3,2,9,8,7,6,5,4,3,2]
            num = cnpj[:12]
        else:
            weights = [6,5,4,3,2,9,8,7,6,5,4,3,2]
            num = cnpj[:13]
        s = sum(int(n)*w for n,w in zip(num, weights))
        r = s % 11
        return '0' if r < 2 else str(11 - r)
    return orig[-2:] == calc_digit(orig,1) + calc_digit(orig,2)

def crc16_ccitt(data: str) -> str:
    crc = 0xFFFF
    for c in data.encode('utf-8'):
        crc ^= c << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return f"{crc:04X}"

def calculate_pro_rata_interest(amount: decimal.Decimal, days_overdue: int, monthly_rate: decimal.Decimal) -> decimal.Decimal:
    if days_overdue <= 0:
        return D('0.00')
    factor = (D('1.0') + monthly_rate) ** (D(days_overdue) / D('30'))
    return (amount * factor - amount).quantize(D('0.01'), context=DECIMAL_CTX)

def calculate_multa(amount: decimal.Decimal, multa_rate: decimal.Decimal) -> decimal.Decimal:
    return (amount * multa_rate).quantize(D('0.01'), context=DECIMAL_CTX)

def calculate_federal_withholdings(service_amount: float, iss_rate: float, irrf_applicable: bool, csll_rate: float, pis_rate: float, cofins_rate: float) -> dict:
    amt = D(str(service_amount))
    breakdown = {}
    iss = (amt * D(str(iss_rate))).quantize(D('0.01'), context=DECIMAL_CTX)
    breakdown['ISS'] = float(iss)
    irrf = D('0.00')
    if irrf_applicable:
        irrf = (amt * D('0.015')).quantize(D('0.01'), context=DECIMAL_CTX)
    breakdown['IRRF'] = float(irrf)
    csll = (amt * D(str(csll_rate))).quantize(D('0.01'), context=DECIMAL_CTX)
    breakdown['CSLL'] = float(csll)
    pis = (amt * D(str(pis_rate))).quantize(D('0.01'), context=DECIMAL_CTX)
    breakdown['PIS'] = float(pis)
    cofins = (amt * D(str(cofins_rate))).quantize(D('0.01'), context=DECIMAL_CTX)
    breakdown['COFINS'] = float(cofins)
    total_retained = sum(breakdown.values())
    net_amount = float((amt - D(str(total_retained))).quantize(D('0.01'), context=DECIMAL_CTX))
    return {
        "gross_amount": float(amt),
        "breakdown": breakdown,
        "total_retained": float(D(str(total_retained)).quantize(D('0.01'), context=DECIMAL_CTX)),
        "net_amount": net_amount
    }

def build_pix_copiaecola_payload(amount: float, receiver_cnpj: str, txid: str) -> str:
    payload = (
        "000201"
        "26580014BR.GOV.BCB.PIX"
        f"01{len(receiver_cnpj):02d}{receiver_cnpj}"
        f"52040000"
        f"5303986"
        f"540{str(int(amount*100)).zfill(6)}"
        f"5802BR"
        f"62070503{txid}"
    )
    crc = crc16_ccitt(payload + "6304")
    return payload + "6304" + crc

def asaas_api_request(endpoint: str, method: str = "GET", data: dict = None, access_token: str = None) -> dict:
    if not access_token or not httpx:
        raise RuntimeError("Asaas API access_token required for live requests.")
    base_url = "https://www.asaas.com/api/v3"
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    url = f"{base_url}/{endpoint.lstrip('/')}"
    with httpx.Client(timeout=10.0) as client:
        if method == "GET":
            resp = client.get(url, headers=headers)
        elif method == "POST":
            resp = client.post(url, headers=headers, json=data)
        else:
            raise ValueError("Unsupported HTTP method.")
        resp.raise_for_status()
        return resp.json()

def validate_payload_types(payload: dict, required: dict):
    for k, t in required.items():
        if k not in payload or not isinstance(payload[k], t):
            raise ValueError(f"Payload missing or invalid type for '{k}' (expected {t.__name__})")

def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dict.")
    action = action.lower()
    if action == "calculate_federal_withholdings":
        required = {
            "service_amount": (float, int),
            "iss_rate": float,
            "irrf_applicable": bool,
            "csll_rate": float,
            "pis_rate": float,
            "cofins_rate": float
        }
        validate_payload_types(payload, required)
        result = calculate_federal_withholdings(
            float(payload["service_amount"]),
            float(payload["iss_rate"]),
            bool(payload["irrf_applicable"]),
            float(payload["csll_rate"]),
            float(payload["pis_rate"]),
            float(payload["cofins_rate"])
        )
        result["status"] = "calculated"
        return result

    elif action == "emit_nfse_with_retention":
        required = {
            "service_amount": (float, int),
            "city_code": str,
            "service_code": str,
            "iss_rate": float,
            "irrf_applicable": bool,
            "csll_rate": float,
            "pis_rate": float,
            "cofins_rate": float,
            "client_cnpj": str
        }
        validate_payload_types(payload, required)
        if not validate_cnpj(payload["client_cnpj"]):
            raise ValueError("Invalid client_cnpj (CNPJ checksum failed).")
        withholdings = calculate_federal_withholdings(
            float(payload["service_amount"]),
            float(payload["iss_rate"]),
            bool(payload["irrf_applicable"]),
            float(payload["csll_rate"]),
            float(payload["pis_rate"]),
            float(payload["cofins_rate"])
        )
        nfse_data = {
            "serviceAmount": float(payload["service_amount"]),
            "cityCode": payload["city_code"],
            "serviceCode": payload["service_code"],
            "clientCnpj": payload["client_cnpj"],
            "retentions": withholdings["breakdown"]
        }
        response = {"nfse_emitted": False, "nfse_data": nfse_data, "status": "offline"}
        access_token = tenant_ctx.get("access_token")
        if access_token and httpx:
            api_payload = {
                "value": float(payload["service_amount"]),
                "serviceCode": payload["service_code"],
                "municipalServiceId": payload["city_code"],
                "customer": {"cnpjCpf": payload["client_cnpj"]},
                "deductions": withholdings["total_retained"],
                "taxes": withholdings["breakdown"]
            }
            try:
                api_result = asaas_api_request(
                    endpoint="nfse",
                    method="POST",
                    data=api_payload,
                    access_token=access_token
                )
                response.update({
                    "nfse_emitted": True,
                    "asaas_nfse_id": api_result.get("id"),
                    "asaas_response": api_result,
                    "status": "emitted"
                })
            except Exception as e:
                response["error"] = str(e)
                response["status"] = "api_error"
        return response

    elif action == "reconcile_retention_payout":
        required = {
            "service_amount": (float, int),
            "total_retained": (float, int),
            "payment_date": str,
            "due_date": str
        }
        validate_payload_types(payload, required)
        due = datetime.strptime(payload["due_date"], "%Y-%m-%d")
        paid = datetime.strptime(payload["payment_date"], "%Y-%m-%d")
        days_overdue = (paid - due).days
        multa = calculate_multa(D(str(payload["service_amount"])), D('0.02')) if days_overdue > 0 else D('0.00')
        juros = calculate_pro_rata_interest(D(str(payload["service_amount"])), days_overdue, D('0.01'))
        payout = D(str(payload["service_amount"])) - D(str(payload["total_retained"])) + multa + juros
        return {
            "reconciled": True,
            "days_overdue": days_overdue,
            "multa": float(multa),
            "juros": float(juros),
            "final_payout": float(payout.quantize(D('0.01'), context=DECIMAL_CTX)),
            "status": "reconciled"
        }

    else:
        return {"error": f"Unknown action '{action}'", "status": "unknown_action"}

def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    event_type = event_type.lower()
    handled = False
    action_result = {}
    if event_type in ("invoice.payment_failed", "payment_overdue"):
        service_amount = float(payload.get("value", 0.0))
        due_date = payload.get("dueDate")
        payment_date = payload.get("paymentDate", datetime.now().strftime("%Y-%m-%d"))
        total_retained = float(payload.get("totalRetained", 0.0))
        action_result = execute_action(
            "reconcile_retention_payout",
            {
                "service_amount": service_amount,
                "total_retained": total_retained,
                "due_date": due_date,
                "payment_date": payment_date
            },
            tenant_ctx
        )
        handled = True
    elif event_type in ("order.paid", "order.created"):
        action_result = execute_action(
            "emit_nfse_with_retention",
            {
                "service_amount": float(payload.get("value", 0.0)),
                "city_code": payload.get("cityCode", ""),
                "service_code": payload.get("serviceCode", ""),
                "iss_rate": float(payload.get("issRate", 0.03)),
                "irrf_applicable": bool(payload.get("irrfApplicable", True)),
                "csll_rate": float(payload.get("csllRate", 0.012)),
                "pis_rate": float(payload.get("pisRate", 0.0065)),
                "cofins_rate": float(payload.get("cofinsRate", 0.03)),
                "client_cnpj": payload.get("clientCnpj", "")
            },
            tenant_ctx
        )
        handled = True
    else:
        handled = False
        action_result = {"info": "Event not handled by domain logic."}
    return {
        "handled": handled,
        "event_type": event_type,
        **action_result
    }