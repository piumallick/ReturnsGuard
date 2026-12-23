"""Typed async clients for the external systems (A12): timeout, retries with backoff and
jitter, and a circuit breaker per dependency.

ReadClient carries the read-only key and is what agent workers get.
WriteClient carries the write key and is constructed ONLY by the outbox relay; it refuses to
start without EXTERNAL_WRITE_KEY, which compose sets only on the relay container.
"""

from __future__ import annotations

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_chain,
    wait_exponential_jitter,
    wait_fixed,
)

from returnguard.config import Settings, get_settings
from returnguard.tools.breaker import CircuitBreaker, CircuitOpen

_BREAKERS: dict[str, CircuitBreaker] = {}


def breaker(name: str) -> CircuitBreaker:
    if name not in _BREAKERS:
        _BREAKERS[name] = CircuitBreaker(name)
    return _BREAKERS[name]


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (429, 500, 502, 503, 504)


def retry_plan(attempts: int | None = None) -> tuple[int, object]:
    """(attempts, wait) for one external call. Policy v4 (LOOP-LIMITS): up to 3 retries after 1, 4 and 16 seconds, then
    the evidence counts as missing and a person decides. Earlier policies keep the shorter jittered backoff."""
    from returnguard.policy.loader import is_v4, load_policy
    rules = load_policy()
    if is_v4(rules):
        lim = rules["loop_limits"]["external_call_retries"]
        return 1 + int(lim["max_retries"]), wait_chain(*[wait_fixed(s * get_settings().retry_backoff_scale)
                                              for s in lim["backoff_seconds"]])
    return attempts or 3, wait_exponential_jitter(initial=0.2, max=2.0)


class _Base:
    def __init__(self, key: str, settings: Settings | None = None, timeout: float = 4.0):
        self.s = settings or get_settings()
        self.http = httpx.AsyncClient(base_url=self.s.mocks_base_url, timeout=timeout,
                                      headers={"Authorization": f"Bearer {key}"})

    async def _call(self, dep: str, method: str, url: str, *, attempts: int | None = None, **kw) -> dict | None:
        br = breaker(dep)
        br.before_call()
        tries, wait = retry_plan(attempts)
        try:
            async for attempt in AsyncRetrying(stop=stop_after_attempt(tries), wait=wait,
                                               retry=retry_if_exception(_retryable), reraise=True):
                with attempt:
                    r = await self.http.request(method, url, **kw)
                    if r.status_code == 404:
                        br.success()
                        return None
                    r.raise_for_status()
                    br.success()
                    return r.json()
        except CircuitOpen:
            raise
        except Exception:
            br.failure()
            raise

    async def aclose(self):
        await self.http.aclose()


class ReadClient(_Base):
    def __init__(self, settings: Settings | None = None):
        s = settings or get_settings()
        super().__init__(s.external_read_key, s)

    async def get_order(self, order_id: str):
        return await self._call("store", "GET", f"/store/orders/{order_id}")

    async def get_charge(self, order_id: str):
        return await self._call("payments", "GET", f"/payments/charges/{order_id}")

    async def get_inspections(self, case_id: str):
        return await self._call("wms", "GET", "/wms/inspections", params={"case_id": case_id})

    async def get_return_history(self, customer_id: str):
        return await self._call("store", "GET", f"/store/customers/{customer_id}/returns", params={"days": 90})

    async def get_customer_profile(self, customer_id: str, before: str):
        return await self._call("store", "GET", f"/store/customers/{customer_id}/profile", params={"before": before})

    async def get_prior_claims(self, customer_id: str, before: str, limit: int = 10, reason: str | None = None):
        params = {"before": before, "limit": limit, **({"reason": reason} if reason else {})}
        return await self._call("store", "GET", f"/store/customers/{customer_id}/claims", params=params)

    async def get_delivery(self, customer_id: str, order_id: str):
        return await self._call("store", "GET", f"/store/customers/{customer_id}/orders/{order_id}/delivery")

    async def get_risk(self, case_id: str, customer_id: str):
        return await self._call("risk", "GET", "/risk/score", params={"case_id": case_id, "customer_id": customer_id},
                                attempts=2)


class WriteClient(_Base):
    """Money and system-of-record writes. Every call carries an Idempotency-Key."""

    def __init__(self, settings: Settings | None = None):
        s = settings or get_settings()
        if not s.external_write_key:
            raise RuntimeError("WriteClient needs EXTERNAL_WRITE_KEY; only the outbox relay may hold it")
        super().__init__(s.external_write_key, s, timeout=8.0)

    async def apply(self, effect_type: str, payload: dict, idempotency_key: str) -> dict:
        routes = {
            "set_disposition": ("wms", "/wms/dispositions"),
            "reset_disposition": ("wms", "/wms/dispositions/reset"),
            "close_return": ("store", "/store/returns/close"),
            "reopen_return": ("store", "/store/returns/reopen"),
            "store_credit": ("store", "/store/credits"),
            "refund": ("payments", "/payments/refunds"),
            "notify_customer": ("store", "/store/notifications"),
        }
        dep, path = routes[effect_type]
        return await self._call(dep, "POST", path, json=payload, headers={"Idempotency-Key": idempotency_key})

    async def charge(self, order_id: str) -> dict:
        return await self._call("payments", "GET", f"/payments/charges/{order_id}")

    async def refundable_balance(self, order_id: str) -> float:
        charge = await self.charge(order_id)
        return round(float(charge["captured_amount"]) - float(charge["refunded_total"])
                     - float(charge.get("bank_reversed_total", 0.0)), 2)
