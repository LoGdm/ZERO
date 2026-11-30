#!/usr/bin/env python3
"""Extract structured payment fields from client payment email exports via OpenRouter."""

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
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

WORKDIR = Path(__file__).resolve().parent
ENV_FILE = WORKDIR / ".env"

INPUT_CSVS = [
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026).csv",
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026) 2.csv",
]
OUTPUT_CSV = WORKDIR / "payments.csv"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

NULL = "null"

Currency = Literal["GBP", "USD", "EUR", "CHF"]

FIELDNAMES = [
    "payee_name",
    "amount",
    "currency",
    "payment_date",
    "sort_code",
    "old_account_code",
    "new_account_code",
]

SYSTEM_PROMPT = """You extract payment instructions from client treasury emails.

Return ONLY valid JSON (no markdown): an object with a single key "payments" whose value is an array of objects, one object per distinct payment in the email.
Use exactly these keys on every object:
- payee_name: beneficiary name (not the client sender)
- amount: numeric string with two decimals, no thousands separators
- currency: one of GBP, USD, EUR, CHF
- payment_date: YYYY-MM-DD when a specific date is requested, otherwise null
- sort_code: UK sort code if present (e.g. 20-45-11), otherwise null
- old_account_code: superseded account / IBAN / account number when mentioned, or the account to pay when there is no account change; otherwise null
- new_account_code: replacement account when the email says to use a new account instead of an old one; otherwise null

Rules:
- If one email requests two payments, return two array elements.
- When only one account is given and no old/new change is described, set new_account_code to null and put the paying account in old_account_code.
- When both old and new accounts appear, fill both fields.
- Missing payment date or sort code must be null.
- Read forwarded thread text (after -----Original Message-----) for old account details when the top message corrects account info.
"""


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


class PaymentRow(BaseModel):
    payee_name: str = Field(min_length=1)
    amount: str
    currency: Currency
    payment_date: str
    sort_code: str
    old_account_code: str
    new_account_code: str

    @field_validator("amount")
    @classmethod
    def normalize_amount(cls, value: str) -> str:
        cleaned = value.replace(",", "").strip()
        if not re.fullmatch(r"\d+\.\d{2}", cleaned):
            raise ValueError("amount must be a number with exactly two decimal places")
        return cleaned

    @field_validator("payment_date")
    @classmethod
    def validate_payment_date(cls, value: str | None) -> str:
        if value is None:
            return NULL
        s = str(value).strip()
        if s.lower() == "null" or s == "":
            return NULL
        if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", s):
            raise ValueError("payment_date must be YYYY-MM-DD or null")
        return s

    @field_validator("sort_code", "old_account_code", "new_account_code")
    @classmethod
    def normalize_nullable_text(cls, value: str | None) -> str:
        if value is None:
            return NULL
        s = str(value).strip()
        return NULL if s == "" or s.lower() == "null" else s

    @field_validator("sort_code")
    @classmethod
    def validate_sort_code(cls, value: str) -> str:
        if value == NULL:
            return value
        if not re.fullmatch(r"\d{2}-\d{2}-\d{2}", value):
            raise ValueError("sort_code must be NN-NN-NN or null")
        return value

    def to_csv_row(self) -> dict[str, str]:
        return self.model_dump()


class PaymentExtraction(BaseModel):
    payments: list[PaymentRow] = Field(min_length=1)


def build_user_prompt(email_body: str, email_id: str) -> str:
    return (
        f"email_id: {email_id}\n\n"
        f"email_body:\n{email_body}\n\n"
        "Extract all payment requests from this email."
    )


def parse_and_validate(content: str) -> list[dict[str, str]]:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence:
        text = fence.group(1).strip()
    data = json.loads(text)
    try:
        extraction = PaymentExtraction.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"Pydantic validation failed: {exc}") from exc
    return [row.to_csv_row() for row in extraction.payments]


def call_openrouter(
    api_key: str, model: str, email_body: str, email_id: str
) -> list[dict[str, str]]:
    payload: dict = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(email_body, email_id)},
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
            "X-Title": "ZERO payment email extractor",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc

    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError(f"OpenRouter returned no choices: {result}")
    content = choices[0]["message"]["content"]
    parsed = parse_and_validate(content)
    if not parsed:
        raise RuntimeError(f"No payment rows parsed for {email_id}: {content[:500]}")
    return parsed


def load_emails() -> list[dict[str, str]]:
    seen: set[str] = set()
    emails: list[dict[str, str]] = []
    for path in INPUT_CSVS:
        if not path.exists():
            sys.exit(f"Missing input file: {path}")
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                eid = row["email_id"]
                if eid in seen:
                    continue
                seen.add(eid)
                emails.append(row)
    return emails


def write_payments(rows: list[dict[str, str]]) -> None:
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract payments from client emails via OpenRouter.")
    parser.add_argument(
        "--test",
        metavar="EMAIL_ID",
        help="Extract a single email (e.g. EM-00021) and print JSON",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="With --test, also write this one row set to payments.csv",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=3.2,
        help="Seconds between API calls in batch mode (free tier rate limits)",
    )
    args = parser.parse_args()

    api_key = require_env("OPENROUTER_API_KEY")
    model = require_env("OPENROUTER_MODEL")
    emails = load_emails()

    if args.test:
        match = next((e for e in emails if e["email_id"] == args.test), None)
        if not match:
            sys.exit(f"Unknown email_id: {args.test}")
        rows = call_openrouter(api_key, model, match["email_body"], match["email_id"])
        print(json.dumps(rows, indent=2))
        if args.write:
            write_payments(rows)
            print(f"Wrote {len(rows)} row(s) to {OUTPUT_CSV.name}", file=sys.stderr)
        return

    payments: list[dict[str, str]] = []
    failures: list[str] = []
    for i, email in enumerate(emails, 1):
        eid = email["email_id"]
        print(f"[{i}/{len(emails)}] {eid}...", file=sys.stderr, flush=True)
        try:
            payments.extend(call_openrouter(api_key, model, email["email_body"], eid))
        except Exception as exc:  # noqa: BLE001 — log and continue batch
            failures.append(f"{eid}: {exc}")
            print(f"  failed: {exc}", file=sys.stderr)
        if i < len(emails):
            time.sleep(args.delay)

    write_payments(payments)
    print(f"Processed {len(emails)} unique emails using model from OPENROUTER_MODEL.")
    print(f"Wrote {len(payments)} payment rows to {OUTPUT_CSV.name}.")
    if failures:
        print(f"Failures ({len(failures)}):")
        for msg in failures[:25]:
            print(f"  {msg}")


if __name__ == "__main__":
    main()