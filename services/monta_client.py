# -*- coding: utf-8 -*-
import logging
import time

import requests
from requests.auth import HTTPBasicAuth

_logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 20


class MontaClient:
    """Thin HTTP client for Monta with basic auth and structured logging."""

    def __init__(self, env, company=None):
        self.env = env
        self.company = company or env.company
        self.last_response_headers = {}

    def _conf(self):
        cfg = self.env["monta.config"].sudo().get_for_company(self.company)
        if not cfg:
            return None

        base = (cfg.base_url or "https://api-v6.monta.nl").rstrip("/")
        user = (cfg.username or "").strip()
        pwd = (cfg.password or "").strip()
        timeout = int(cfg.timeout or DEFAULT_TIMEOUT)
        return base, user, pwd, timeout

    @staticmethod
    def _summarize_payload_for_log(payload):
        """Return a non-PII one-line summary for Odoo server logs (never logs addresses/emails/phones)."""
        if not isinstance(payload, dict):
            return ""
        parts = []
        if payload.get("WebshopOrderId"):
            parts.append(f"WebshopOrderId={payload.get('WebshopOrderId')}")
        if payload.get("Reference"):
            parts.append(f"Reference={payload.get('Reference')}")
        if isinstance(payload.get("Lines"), list):
            parts.append(f"Lines={len(payload['Lines'])}")
        return " | ".join(parts)

    @staticmethod
    def _sanitize_error_body_for_log(body, raw_text=""):
        """Extract concise non-PII error messages for server logs (strips ConsumerDetails/addresses)."""
        parts = []
        if isinstance(body, dict):
            reasons = body.get("OrderInvalidReasons") or body.get("OrderDeleteInvalidReasons")
            if isinstance(reasons, list):
                for r in reasons:
                    if isinstance(r, dict):
                        code = r.get("Code", r.get("code"))
                        msg = (r.get("Message") or r.get("message") or "").strip()
                        if msg:
                            parts.append(f"[Code {code}] {msg}" if code is not None else msg)
                    elif r:
                        parts.append(str(r).strip())
            errs = body.get("errors") or body.get("Errors") or body.get("ModelState")
            if isinstance(errs, dict):
                for field_name, msgs in errs.items():
                    if isinstance(msgs, list):
                        for m in msgs:
                            parts.append(f"{field_name}: {m}")
                    elif msgs:
                        parts.append(f"{field_name}: {msgs}")
            elif isinstance(errs, list):
                for e in errs:
                    parts.append(str(e).strip())
            if not parts:
                for k in ("Message", "message", "title", "detail", "error", "note"):
                    val = body.get(k)
                    if val and isinstance(val, (str, int, float)):
                        parts.append(str(val).strip())
        if parts:
            return "; ".join(parts)[:300]
        # Never dump raw JSON containing ConsumerDetails/addresses
        low = (raw_text or "").lower()
        if any(k in low for k in ("consumerdetails", "deliveryaddress", "invoiceaddress", "emailaddress", "phonenumber", "postalcode")):
            return "(error response redacted from server log — see Monta Logs)"
        return (raw_text or "")[:300]

    def request(self, order, method, path, payload=None, headers=None):
        conf = self._conf()
        if not conf:
            return 0, {"error": f"Monta not configured or company not allowed ({self.company.display_name})."}

        base, user, pwd, timeout = conf
        method_u = (method or "GET").upper()
        url = f"{base}/{(path or '').lstrip('/')}"

        req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            req_headers.update(headers)

        start = time.time()
        payload_summary = self._summarize_payload_for_log(payload)
        if payload_summary:
            _logger.info("[Monta API] %s %s | User: %s | %s", method_u, url, user, payload_summary)
        else:
            _logger.info("[Monta API] %s %s | User: %s", method_u, url, user)

        # Request log (full payload stays ONLY in monta.sale.log)
        if order:
            try:
                order._create_monta_log(
                    {
                        "request": {
                            "method": method_u,
                            "url": url,
                            "headers": req_headers,
                            "auth_user": user,
                            "payload": payload,
                        }
                    },
                    "info",
                    tag="Monta API",
                    console_summary=f"[Monta API] request {method_u} {url}",
                )
            except Exception:
                _logger.exception("[Monta API] Failed to write request log")

        try:
            self.last_response_headers = {}
            resp = requests.request(
                method=method_u,
                url=url,
                headers=req_headers,
                json=payload,
                auth=HTTPBasicAuth(user, pwd) if (user or pwd) else None,
                timeout=timeout,
            )
            self.last_response_headers = dict(getattr(resp, "headers", None) or {})

            elapsed = time.time() - start
            try:
                body = resp.json()
            except Exception:
                body = {"raw": (resp.text or "")[:1000]}

            msg = "[Monta API] %s %s | Status: %s | Time: %.2fs" % (method_u, url, resp.status_code, elapsed)
            (_logger.info if resp.ok else _logger.error)(msg)
            if not resp.ok:
                err_summary = self._sanitize_error_body_for_log(body, resp.text or "")
                if err_summary:
                    _logger.error("[Monta API] Error Summary: %s", err_summary)

            # Response log (full body stays ONLY in monta.sale.log)
            if order:
                try:
                    order._create_monta_log(
                        {"response": {"status": resp.status_code, "time_seconds": round(elapsed, 2), "body": body}},
                        "info" if resp.ok else "error",
                        tag="Monta API",
                        console_summary=f"[Monta API] response {method_u} {url} -> {resp.status_code}",
                    )
                except Exception:
                    _logger.exception("[Monta API] Failed to write response log")

            return resp.status_code, body

        except requests.RequestException as e:
            elapsed = time.time() - start
            _logger.error(
                "[Monta API] %s %s | Request failed after %.2fs | %s",
                method_u,
                url,
                elapsed,
                str(e),
            )
            if order:
                try:
                    order._create_monta_log(
                        {"exception": str(e)},
                        "error",
                        tag="Monta API",
                        console_summary="[Monta API] exception",
                    )
                except Exception:
                    _logger.exception("[Monta API] Failed to write exception log")

            return 0, {"error": str(e)}
