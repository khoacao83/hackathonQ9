"""
Deterministic mock LLM — no API key needed, fully reproducible for demos.

Every response is a *real* unified diff that goes through the same Patch Gate
and patch applier as a diff produced by a real model. The mock deliberately
returns an incomplete fix on attempt 1 so the self-healing loop is exercised:

  banking/payment_service.py
    attempt 1 -> checks `amount` and `fee` separately (still wrong)
    attempt 2 -> checks `amount + fee` (correct)

  inventory/*
    attempt 1 -> fixes only InventoryStore.get_available
    attempt 2 -> fixes inventory_store + reservation_service + order_service

For any other target the mock has no canned answer and returns an empty patch,
which the Patch Gate rejects (-> NEED_DEVELOPER_REVIEW). Configure a real
backend (proxy bridge / Copilot API) for arbitrary projects.
"""

# ── Banking patches ─────────────────────────────────────────────────────────
_BANKING_PATCH_1 = """\
--- a/app/banking/payment_service.py
+++ b/app/banking/payment_service.py
@@ -16,7 +16,7 @@
         fee = calculate_transfer_fee(amount)
         sender_balance = self.store.get_balance(from_account)

-        if sender_balance < amount:
+        if sender_balance < amount or sender_balance < fee:
             return {
                 "status": "declined",
                 "reason": "Insufficient funds",
"""

_BANKING_PATCH_2 = """\
--- a/app/banking/payment_service.py
+++ b/app/banking/payment_service.py
@@ -16,7 +16,7 @@
         fee = calculate_transfer_fee(amount)
         sender_balance = self.store.get_balance(from_account)

-        if sender_balance < amount:
+        if sender_balance < amount + fee:
             return {
                 "status": "declined",
                 "reason": "Insufficient funds",
"""

# ── Inventory patches ───────────────────────────────────────────────────────
_INVENTORY_STORE_DIFF = """\
--- a/app/inventory/inventory_store.py
+++ b/app/inventory/inventory_store.py
@@ -16,11 +16,7 @@ class InventoryStore:

     def get_available(self, product_id: str) -> int:
         product = self.products[product_id]
-
-        # BUG:
-        # Available stock should be stock - reserved.
-        # Current implementation ignores reserved quantity.
-        return product["stock"]
+        return product["stock"] - product["reserved"]

     def increase_reserved(self, product_id: str, quantity: int):
         self.products[product_id]["reserved"] += quantity
"""

_RESERVATION_SERVICE_DIFF = """\
--- a/app/inventory/reservation_service.py
+++ b/app/inventory/reservation_service.py
@@ -20,24 +20,23 @@ class ReservationService:
         }

     def release(self, product_id: str, quantity: int):
-        # BUG:
-        # No validation. It can reduce reserved below zero.
-        self.inventory_store.decrease_reserved(product_id, quantity)
+        current = self.inventory_store.get_reserved(product_id)
+        actual = min(quantity, current)
+        if actual > 0:
+            self.inventory_store.decrease_reserved(product_id, actual)

         return {
             "status": "released",
             "product_id": product_id,
-            "quantity": quantity,
+            "quantity": actual,
         }

     def commit(self, product_id: str, quantity: int):
-        # BUG:
-        # It decreases stock but does not decrease reserved.
-        # After a successful order, reserved quantity remains stuck.
         self.inventory_store.decrease_stock(product_id, quantity)
+        self.inventory_store.decrease_reserved(product_id, quantity)

         return {
             "status": "committed",
"""

_ORDER_SERVICE_DIFF = """\
--- a/app/inventory/order_service.py
+++ b/app/inventory/order_service.py
@@ -18,9 +18,7 @@ class OrderService:
         )

         if payment["status"] != "paid":
-            # BUG:
-            # Payment failed but reservation is not released.
-            # This causes reserved stock to remain stuck.
+            self.reservation_service.release(product_id, quantity)
             return {
                 "status": "declined",
                 "reason": "Payment failed",
"""

_INVENTORY_PATCH_1 = _INVENTORY_STORE_DIFF
_INVENTORY_PATCH_2 = _INVENTORY_STORE_DIFF + _RESERVATION_SERVICE_DIFF + _ORDER_SERVICE_DIFF


_SYSTEM_RULES = """SYSTEM ROLE:
You are an AI Code Assembly Line component.
You must prioritize safety, minimal change, testability, and auditability.

CONSTRAINTS:
1. Do not modify unrelated files.
2. Do not invent requirements.
3. Prefer minimal patch.
4. Preserve existing public API unless required.
5. Generated code must pass existing tests.
6. If test error is provided, fix only that error.
7. Output must be machine-readable.
8. Never modify tests, configs, secrets or files outside the project."""


def build_prompt_parts(
    task: str,
    target_file: str,
    related_files: list[str],
    optimized_context: str,
    error_summary: str,
    objective: str,
    previous_patch: str = "",
) -> tuple[str, str]:
    """
    Split the prompt into a part that is identical for every attempt of a run
    (rules, task, context) and a per-attempt part (feedback, previous patch).
    Backends with prompt caching cache the first part across self-healing.
    """
    stable = f"""{_SYSTEM_RULES}

INPUT:
- User task: {task}
- Target file: {target_file}
- Related files: {related_files}
- Optimized context:
{optimized_context}"""

    volatile = f"""OBJECTIVE:
{objective}

ERROR SUMMARY IF ANY:
{error_summary}"""
    if previous_patch.strip():
        volatile += f"""

YOUR PREVIOUS PATCH (it did not pass; do not repeat the same mistake, produce a
complete new patch against the ORIGINAL files shown above, not on top of this one):
{previous_patch.strip()}"""
    volatile += """

EXPECTED OUTPUT:
Return only a unified diff with paths relative to the project root
(--- a/<path> / +++ b/<path>). No prose, no markdown fences."""
    return stable, volatile


def _build_prompt(
    task: str,
    target_file: str,
    related_files: list[str],
    optimized_context: str,
    error_summary: str,
    objective: str,
    previous_patch: str = "",
) -> str:
    """Build the unified structured prompt shared by every LLM backend."""
    stable, volatile = build_prompt_parts(
        task, target_file, related_files, optimized_context, error_summary, objective, previous_patch,
    )
    return f"{stable}\n\n{volatile}"


def build_objective(error_feedback: str) -> str:
    return (
        "Fix the failing behavior identified in the error summary."
        if error_feedback
        else "Generate a minimal patch to satisfy the user task."
    )


def generate_patch(
    task: str,
    context: str,
    attempt: int = 1,
    error_feedback: str = "",
    target_file: str = "",
    related_files: list[str] | None = None,
    previous_patch: str = "",
    **_: object,
) -> str:
    """
    Simulate an LLM generating a patch.

    The structured prompt is still built (mirrors real usage), but the mock
    ignores it and returns a deterministic unified diff per demo domain.
    """
    _build_prompt(
        task=task,
        target_file=target_file,
        related_files=related_files or [],
        optimized_context=context,
        error_summary=error_feedback,
        objective=build_objective(error_feedback),
        previous_patch=previous_patch,
    )

    normalized = "/" + target_file.replace("\\", "/").lstrip("/")
    if "/app/inventory/" in normalized:
        return _INVENTORY_PATCH_1 if attempt == 1 else _INVENTORY_PATCH_2
    if normalized.endswith("/app/banking/payment_service.py"):
        return _BANKING_PATCH_1 if attempt == 1 else _BANKING_PATCH_2

    print(f"       [mock_client] No canned patch for '{target_file}' — returning empty patch")
    return ""
