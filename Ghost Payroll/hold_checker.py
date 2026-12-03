#!/usr/bin/env python3
"""Compare payments.csv to settlement accounts on file via OpenRouter; set hold + hold_reason."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal

import openpyxl
from pydantic import BaseModel, ValidationError, field_validator, model_validator

WORKDIR = Path(__file__).resolve().parent
ENV_FILE = WORKDIR / ".env"
PAYMENTS_CSV = WORKDIR / "payments.csv"
ACCOUNTS_XLSX_CANDIDATES = (
    WORKDIR / "Files" / "Client Settlement Accounts on File.xlsx",
    WORKDIR.parent / "Client Settlement Accounts on File.xlsx",
)
CHECKPOINT_FILE = WORKDIR / "hold_checkpoint.json"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_INTER_ROW_DELAY = 4.0
DEFAULT_RATE_LIMIT_WAIT = 60.0
NULL = "null"

OUTPUT_FIELDNAMES = [
    "email_id",
    "payee_name",
    "amount",
    "currency",
    "payment_date",
    "sort_code",
    "old_account_code",
    "new_account_code",
    "hold",
    "hold_reason",
]

SYSTEM_PROMPT = """You are a payment release checker for corporate settlement accounts.

Decide whether a payment must be held by comparing it to the account record on file.

Normalization (already applied to account_number_on_file_normalized and payment_account_normalized):
- Strip spaces and all non-alphanumeric characters; compare case-insensitively.
- If the payment has a UK sort_code, payment_account_normalized is account + SORT + sort_code digits, matching how some on-file UK accounts store the sort code.

Which payment account to compare:
- If new_account_code is present (not null), use that.
- Otherwise use old_account_code.

Hold rules (hold="yes" if ANY apply; hold="no" only if NONE apply):
1. hold="no" when the chosen payment account matches account_number_on_file_normalized AND currency matches AND nothing required is missing AND none of the hold rules below apply.
2. hold="yes" when any field that can be compared is inconsistent (account mismatch, currency mismatch, wrong payee linkage).
3. hold="yes" when any required information is missing (payee not on file, missing account, missing currency, missing amount, missing payment_date, or on-file record missing account/currency/last_verified/call_back_contact).
4. hold="yes" with reason "account shared with another payee" when the payment uses a normalized account that appears under more than one Payee Name on file (account_shared_with_other_payees is true).
5. hold="yes" with reason "bank details changed in email" whenever new_account_code is not null.

Return ONLY valid JSON (no markdown) with exactly these keys:
- hold: "yes" or "no"
- hold_reason: short plain-English reason when hold is "yes"; use null when hold is "no"
"""


class RateLimitError(RuntimeError):
    """OpenRouter or upstream provider returned HTTP 429."""


def load_dotenv() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def require_env(name: str) -> str:
    load_dotenv()
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"{name} is not set. Add it to .env (never commit .env).")
    return value


def is_null(value: Any) -> bool:
    return value is None or str(value).strip() == "" or str(value).strip().lower() == "null"


def normalize_alnum(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()


def payment_account_normalized(account: str, sort_code: str) -> str:
    key = normalize_alnum(account)
    if not key:
        return ""
    if not is_null(sort_code):
        key = f"{key}SORT{normalize_alnum(sort_code)}"
    return key


class HoldDecision(BaseModel):
    hold: Literal["yes", "no"]
    hold_reason: str

    @field_validator("hold_reason", mode="before")
    @classmethod
    def coerce_reason(cls, value: object) -> object:
        if value is None:
            return NULL
        if isinstance(value, str):
            s = value.strip()
            return NULL if s == "" or s.lower() == "null" else s
        return value

    @model_validator(mode="after")
    def normalize_reason_for_hold(self) -> HoldDecision:
        if self.hold == "no":
            self.hold_reason = NULL
        elif self.hold_reason == NULL:
            self.hold_reason = "held: rule triggered without detail"
        return self


def resolve_accounts_xlsx() -> Path:
    for path in ACCOUNTS_XLSX_CANDIDATES:
        if path.exists():
            return path
    tried = ", ".join(str(p) for p in ACCOUNTS_XLSX_CANDIDATES)
    sys.exit(f"Missing settlement accounts file. Tried: {tried}")


def load_accounts_on_file(path: Path) -> tuple[dict[str, dict[str, str]], set[str]]:
    """Return (by_payee, shared_normalized_accounts).

    shared_normalized_accounts are account_number_on_file_normalized values that
    appear under more than one distinct Payee Name.
    """
    if not path.exists():
        sys.exit(f"Missing settlement accounts file: {path}")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Accounts On File"]
    rows = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(rows)]
    by_payee: dict[str, dict[str, str]] = {}
    payees_by_account: dict[str, set[str]] = {}
    for raw in rows:
        rec = {headers[i]: raw[i] for i in range(len(headers))}
        payee = str(rec.get("Payee Name") or "").strip()
        if not payee:
            continue
        account_raw = rec.get("Account Number On File")
        account_norm = normalize_alnum(account_raw)
        by_payee[payee.upper()] = {
            "client_id": str(rec.get("Client ID") or "").strip(),
            "client_name": str(rec.get("Client Name") or "").strip(),
            "payee_name": payee,
            "account_number_on_file": "" if account_raw is None else str(account_raw).strip(),
            "account_number_on_file_normalized": account_norm,
            "account_currency": str(rec.get("Account Currency") or "").strip(),
            "last_verified_on": ""
            if rec.get("Last Verified On") is None
            else str(rec.get("Last Verified On")).strip(),
            "call_back_contact": str(rec.get("Call-back Contact") or "").strip(),
        }
        if account_norm:
            payees_by_account.setdefault(account_norm, set()).add(payee.upper())
    wb.close()
    shared = {acct for acct, payees in payees_by_account.items() if len(payees) > 1}
    return by_payee, shared


def chosen_payment_account(row: dict[str, str]) -> str:
    if not is_null(row.get("new_account_code")):
        return str(row["new_account_code"]).strip()
    if not is_null(row.get("old_account_code")):
        return str(row["old_account_code"]).strip()
    return NULL


def deterministic_hold(
    row: dict[str, str],
    on_file: dict[str, str] | None,
    shared_accounts: set[str],
) -> HoldDecision:
    """Local fallback mirroring the OpenRouter rules."""
    reasons: list[str] = []

    if not is_null(row.get("new_account_code")):
        reasons.append("bank details changed in email")

    if is_null(row.get("payee_name")):
        reasons.append("payee_name is missing")
    if is_null(row.get("currency")):
        reasons.append("currency is missing")
    if is_null(row.get("amount")):
        reasons.append("amount is missing")
    if is_null(row.get("payment_date")):
        reasons.append("payment_date is missing")

    account = chosen_payment_account(row)
    if account == NULL:
        reasons.append("account number is missing")
        pay_key = ""
    else:
        pay_key = payment_account_normalized(account, row.get("sort_code", NULL))

    if pay_key and pay_key in shared_accounts:
        reasons.append("account shared with another payee")
    elif on_file and on_file.get("account_number_on_file_normalized") in shared_accounts:
        # Payee's on-file account is shared even if payment key formatting differs slightly.
        reasons.append("account shared with another payee")

    if on_file is None:
        reasons.append("payee not found on file")
    else:
        if is_null(on_file.get("account_number_on_file")):
            reasons.append("account number on file is missing")
        if is_null(on_file.get("account_currency")):
            reasons.append("account currency on file is missing")
        if is_null(on_file.get("last_verified_on")):
            reasons.append("last verified date on file is missing")
        if is_null(on_file.get("call_back_contact")):
            reasons.append("call-back contact on file is missing")

        if pay_key and on_file.get("account_number_on_file_normalized"):
            if pay_key != on_file["account_number_on_file_normalized"]:
                which = "new_account_code" if not is_null(row.get("new_account_code")) else "old_account_code"
                reasons.append(f"{which} does not match account number on file")
        currency = (row.get("currency") or "").strip().upper()
        on_ccy = (on_file.get("account_currency") or "").strip().upper()
        if currency and on_ccy and currency != on_ccy:
            reasons.append("currency does not match account currency on file")

    if reasons:
        # Preserve stable priority: bank-change and shared-account first when present.
        return HoldDecision(hold="yes", hold_reason="; ".join(reasons))
    return HoldDecision(hold="no", hold_reason=NULL)


def build_user_prompt(
    row: dict[str, str],
    on_file: dict[str, str] | None,
    shared_accounts: set[str],
) -> str:
    account = chosen_payment_account(row)
    pay_key = (
        NULL
        if account == NULL
        else payment_account_normalized(account, row.get("sort_code", NULL)) or NULL
    )
    on_file_key = (on_file or {}).get("account_number_on_file_normalized", "")
    shared = bool(
        (pay_key and pay_key != NULL and pay_key in shared_accounts)
        or (on_file_key and on_file_key in shared_accounts)
    )
    payload = {
        "payment": {
            "email_id": row.get("email_id"),
            "payee_name": row.get("payee_name"),
            "amount": row.get("amount"),
            "currency": row.get("currency"),
            "payment_date": row.get("payment_date"),
            "sort_code": row.get("sort_code"),
            "old_account_code": row.get("old_account_code"),
            "new_account_code": row.get("new_account_code"),
            "account_used_for_match": account,
            "payment_account_normalized": pay_key,
            "bank_details_changed_in_email": not is_null(row.get("new_account_code")),
            "account_shared_with_other_payees": shared,
        },
        "account_on_file": on_file if on_file is not None else NULL,
    }
    return (
        "Compare this payment to the settlement account on file and decide hold / hold_reason.\n\n"
        + json.dumps(payload, indent=2)
    )


def parse_hold_response(content: str) -> HoldDecision:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence:
        text = fence.group(1).strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("OpenRouter response is not a JSON object")
    return HoldDecision.model_validate(data)


def call_openrouter(api_key: str, model: str, user_prompt: str) -> HoldDecision:
    payload: dict = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        OPENROUTER_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/LoGdm/ZERO",
            "X-Title": "ZERO payment hold checker",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            raise RateLimitError(f"OpenRouter HTTP 429: {err_body}") from exc
        raise RuntimeError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc

    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError(f"OpenRouter returned no choices: {result}")
    content = choices[0]["message"]["content"]
    return parse_hold_response(content)


def call_openrouter_with_rate_limit_retry(
    api_key: str,
    model: str,
    user_prompt: str,
    rate_limit_wait: float,
) -> HoldDecision:
    while True:
        try:
            return call_openrouter(api_key, model, user_prompt)
        except RateLimitError:
            print(
                f"  rate limited, waiting {int(rate_limit_wait)}s before retry...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(rate_limit_wait)


def row_key(row: dict[str, str], index: int) -> str:
    """Stable id for resume when email_id can repeat across multi-payment emails."""
    return f"{index}:{row.get('email_id', '')}:{row.get('payee_name', '')}:{row.get('amount', '')}"


def load_checkpoint() -> set[str]:
    if not CHECKPOINT_FILE.exists():
        return set()
    try:
        data = json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return set(data.get("completed", []))


def save_checkpoint(completed: set[str]) -> None:
    CHECKPOINT_FILE.write_text(
        json.dumps({"completed": sorted(completed)}, indent=2) + "\n",
        encoding="utf-8",
    )


def load_payments(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        sys.exit(f"Missing payments file: {path}")
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_payments(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = {k: row.get(k, NULL) for k in OUTPUT_FIELDNAMES}
            if is_null(out.get("hold_reason")) and out.get("hold") == "no":
                out["hold_reason"] = NULL
            writer.writerow(out)


def decide_row(
    row: dict[str, str],
    on_file: dict[str, str] | None,
    shared_accounts: set[str],
    *,
    api_key: str | None,
    model: str | None,
    use_openrouter: bool,
    rate_limit_wait: float,
) -> HoldDecision:
    local = deterministic_hold(row, on_file, shared_accounts)
    if not use_openrouter:
        return local
    assert api_key is not None and model is not None
    prompt = build_user_prompt(row, on_file, shared_accounts)
    try:
        decision = call_openrouter_with_rate_limit_retry(
            api_key, model, prompt, rate_limit_wait
        )
        # Prefer model reason text, but never trust a contradictory hold vs hard missing/mismatch facts.
        if local.hold == "yes" and decision.hold == "no":
            return local
        if decision.hold == "yes" and decision.hold_reason == NULL:
            return HoldDecision(hold="yes", hold_reason=local.hold_reason)
        return decision
    except (ValidationError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"  OpenRouter parse/call failed, using local rules: {exc}", file=sys.stderr)
        return local


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Set hold and hold_reason on payments.csv using settlement accounts + OpenRouter."
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Apply hold rules locally without calling OpenRouter",
    )
    parser.add_argument(
        "--test",
        metavar="EMAIL_ID",
        help="Check a single email_id and print JSON (all rows for that email)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="With --test, write decisions back into payments.csv for those rows",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_INTER_ROW_DELAY,
        help=f"Seconds between OpenRouter calls (default: {DEFAULT_INTER_ROW_DELAY})",
    )
    parser.add_argument(
        "--rate-limit-wait",
        type=float,
        default=DEFAULT_RATE_LIMIT_WAIT,
        help=f"Seconds to wait after HTTP 429 (default: {DEFAULT_RATE_LIMIT_WAIT})",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Clear hold checkpoint and recompute every row",
    )
    args = parser.parse_args()

    use_openrouter = not args.local
    api_key = require_env("OPENROUTER_API_KEY") if use_openrouter else None
    model = require_env("OPENROUTER_MODEL") if use_openrouter else None

    accounts, shared_accounts = load_accounts_on_file(resolve_accounts_xlsx())
    payments = load_payments(PAYMENTS_CSV)

    if args.reset and CHECKPOINT_FILE.exists():
        CHECKPOINT_FILE.unlink()

    if args.test:
        matches = [(i, p) for i, p in enumerate(payments) if p.get("email_id") == args.test]
        if not matches:
            sys.exit(f"Unknown email_id: {args.test}")
        results = []
        for i, row in matches:
            on_file = accounts.get((row.get("payee_name") or "").strip().upper())
            decision = decide_row(
                row,
                on_file,
                shared_accounts,
                api_key=api_key,
                model=model,
                use_openrouter=use_openrouter,
                rate_limit_wait=args.rate_limit_wait,
            )
            row["hold"] = decision.hold
            row["hold_reason"] = decision.hold_reason
            results.append(
                {
                    "email_id": row.get("email_id"),
                    "payee_name": row.get("payee_name"),
                    "hold": decision.hold,
                    "hold_reason": decision.hold_reason,
                }
            )
        print(json.dumps(results, indent=2))
        if args.write:
            write_payments(PAYMENTS_CSV, payments)
            print(f"Updated {len(matches)} row(s) in {PAYMENTS_CSV.name}", file=sys.stderr)
        return

    completed = set() if args.reset else load_checkpoint()
    pending = [(i, p) for i, p in enumerate(payments) if row_key(p, i) not in completed]
    if completed:
        print(
            f"Resuming: {len(completed)} row(s) done, {len(pending)} remaining.",
            file=sys.stderr,
        )

    failures: list[str] = []
    for n, (i, row) in enumerate(pending, 1):
        key = row_key(row, i)
        eid = row.get("email_id", "")
        if use_openrouter:
            print(f"[{n}/{len(pending)}] {eid} {row.get('payee_name', '')}...", file=sys.stderr, flush=True)
        on_file = accounts.get((row.get("payee_name") or "").strip().upper())
        try:
            decision = decide_row(
                row,
                on_file,
                shared_accounts,
                api_key=api_key,
                model=model,
                use_openrouter=use_openrouter,
                rate_limit_wait=args.rate_limit_wait,
            )
            row["hold"] = decision.hold
            row["hold_reason"] = decision.hold_reason
            completed.add(key)
            if use_openrouter:
                save_checkpoint(completed)
                write_payments(PAYMENTS_CSV, payments)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{eid}: {exc}")
            print(f"  failed: {exc}", file=sys.stderr)

        if use_openrouter and n < len(pending):
            time.sleep(args.delay)

    write_payments(PAYMENTS_CSV, payments)
    save_checkpoint(completed)
    yes = sum(1 for p in payments if p.get("hold") == "yes")
    no = sum(1 for p in payments if p.get("hold") == "no")
    print(
        f"Finished. hold yes={yes}, no={no}, total={len(payments)}, "
        f"shared accounts on file={len(shared_accounts)} -> {PAYMENTS_CSV.name}"
    )
    if failures:
        print(f"Failures ({len(failures)}):")
        for msg in failures[:25]:
            print(f"  {msg}")


if __name__ == "__main__":
    main()
