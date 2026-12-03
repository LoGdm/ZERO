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
CHECKPOINT_FILE = WORKDIR / "payments_checkpoint.json"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_INTER_EMAIL_DELAY = 4.0
DEFAULT_RATE_LIMIT_WAIT = 60.0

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

OUTPUT_FIELDNAMES = ["email_id", *FIELDNAMES]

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

Output hygiene (critical):
- payee_name must be only the beneficiary name — never include "account", IBANs, or account numbers.
- Account fields must be complete (full IBAN or full hyphenated account), never a bare country prefix like GB29 or GB75.
- Never append payment dates to account fields (no "by 2026-09-09" or "on 2026-09-16" on an account).
"""


ACCOUNT_DATE_TAIL = re.compile(
    r"\s+(?:by|on)\s+20\d{2}(?:-\d{2}-\d{2})?.*$",
    re.IGNORECASE,
)
IBAN_RE = re.compile(
    r"\b((?:GB|DE|FR|IE|IT|GR|CH|NO|NL)\d{2}(?:\s*[A-Z0-9]){4,})\b",
    re.IGNORECASE,
)
HYPHEN_ACCOUNT_RE = re.compile(r"\b(\d{4}-\d{3}-\d{4})\b")
PAYEE_ACCOUNT_SUFFIX = re.compile(
    r"\s+(?:account|IBAN)\s+[A-Z]{2}\d{2}.*$",
    re.IGNORECASE,
)
ACCOUNT_CHANGE = re.compile(
    r"(?i)(instead\s+of|previous\s+account|former\s+iban|new\s+iban|new\s+account|"
    r"superseded\s+by|prior\s+account|replaced\s+by|has\s+been\s+retired|"
    r"is\s+discontinued|replaces\s+our\s+saved)"
)
ACCOUNT_PAIR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"Old\s+account\s+(?P<old>[\d\-A-Z\s]+?)\s+has\s+been\s+superseded\s+by\s+(?P<new>[\d\-A-Z\s]+?)"
        r"(?:\s|\.|,)",
        re.IGNORECASE,
    ),
    re.compile(
        r"Previous\s+IBAN\s+(?P<old>[A-Z0-9\s]+?)\s+is\s+closed\.\s+New\s+IBAN\s+(?P<new>[A-Z0-9\s]+?)(?:\s|\.)",
        re.IGNORECASE,
    ),
    re.compile(
        r"prior\s+account\s+(?P<old>[A-Z0-9\s]+?)\s+is\s+discontinued\.\s+Use\s+(?P<new>[A-Z0-9\s]+?)(?:\s|\.)",
        re.IGNORECASE,
    ),
    re.compile(
        r"use\s+(?:account\s+)?(?P<new>[\d\-A-Z\s]+?)\s+instead\s+of\s+(?P<old>[\d\-A-Z\s]+?)(?:\s|\.|,)",
        re.IGNORECASE,
    ),
    re.compile(
        r"Old\s+account\s+(?P<old>[\d\-A-Z\s]+?)\s+is\s+retired\.\s+New\s+account\s+(?P<new>[\d\-A-Z\s]+?)\s+applies",
        re.IGNORECASE,
    ),
)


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

    @field_validator(
        "payment_date",
        "sort_code",
        "old_account_code",
        "new_account_code",
        mode="before",
    )
    @classmethod
    def coerce_json_nulls(cls, value: object) -> object:
        if value is None:
            return NULL
        if isinstance(value, str):
            s = value.strip()
            return NULL if s == "" or s.lower() == "null" else s
        return value

    @field_validator("payment_date")
    @classmethod
    def validate_payment_date(cls, value: str) -> str:
        if value == NULL:
            return value
        if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", value):
            raise ValueError("payment_date must be YYYY-MM-DD or null")
        return value

    @field_validator("sort_code")
    @classmethod
    def validate_sort_code(cls, value: str) -> str:
        if value == NULL:
            return value
        if not re.fullmatch(r"\d{2}-\d{2}-\d{2}", value):
            raise ValueError("sort_code must be NN-NN-NN or null")
        return value

    @field_validator("payee_name")
    @classmethod
    def payee_must_not_be_account(cls, value: str) -> str:
        if IBAN_RE.search(value) or PAYEE_ACCOUNT_SUFFIX.search(value):
            raise ValueError("payee_name must not contain account numbers or IBANs")
        return value.strip()

    @field_validator("old_account_code", "new_account_code")
    @classmethod
    def account_must_be_complete_or_null(cls, value: str) -> str:
        if value == NULL:
            return value
        if ACCOUNT_DATE_TAIL.search(value):
            raise ValueError("account fields must not include payment dates")
        if HYPHEN_ACCOUNT_RE.fullmatch(value):
            return value
        if re.fullmatch(r"\d{4}\s+\d{4}", value):
            return value
        if IBAN_RE.fullmatch(value):
            return value
        if re.fullmatch(r"[A-Z]{2}\d{2}", value, re.IGNORECASE):
            raise ValueError("account code looks truncated; use full IBAN or account number")
        if len(value) < 8:
            raise ValueError("account code looks truncated; use full IBAN or account number")
        return value

    def to_csv_row(self) -> dict[str, str]:
        return self.model_dump()


class PaymentExtraction(BaseModel):
    payments: list[PaymentRow] = Field(min_length=1)


def scrub_account_code(raw: str) -> str:
    if raw == NULL:
        return NULL
    cleaned = ACCOUNT_DATE_TAIL.sub("", raw)
    cleaned = re.sub(r"\s+", " ", cleaned.strip())
    return cleaned or NULL


def scrub_payee_name(name: str) -> str:
    name = PAYEE_ACCOUNT_SUFFIX.sub("", name.strip())
    match = IBAN_RE.search(name)
    if match:
        name = name[: match.start()].strip()
    name = re.sub(r"\s+", " ", name)
    return name.strip(" .,")


def primary_payment_account(email_body: str) -> str | None:
    main = email_body.split("-----Original Message-----")[0]
    m = IBAN_RE.search(main)
    if m:
        return scrub_account_code(m.group(1))
    m = HYPHEN_ACCOUNT_RE.search(main)
    if m:
        return m.group(1)
    return None


def account_pair_from_body(email_body: str) -> tuple[str, str] | None:
    for pattern in ACCOUNT_PAIR_PATTERNS:
        m = pattern.search(email_body)
        if not m:
            continue
        old_a = scrub_account_code(m.group("old"))
        new_a = scrub_account_code(m.group("new"))
        if old_a != NULL and new_a != NULL and len(new_a) >= 12:
            return old_a, new_a
    return None


def finalize_payment_row(row: dict[str, str], email_body: str) -> dict[str, str]:
    """Normalize rows to match tool output rules (no API)."""
    out = dict(row)
    out["payee_name"] = scrub_payee_name(out["payee_name"])
    out["old_account_code"] = scrub_account_code(out["old_account_code"])
    out["new_account_code"] = scrub_account_code(out["new_account_code"])

    pair = account_pair_from_body(email_body)
    if pair:
        old_a, new_a = pair
        out["old_account_code"] = old_a
        out["new_account_code"] = new_a
    elif out["new_account_code"] != NULL and (
        len(out["new_account_code"]) < 12 or not HYPHEN_ACCOUNT_RE.fullmatch(out["new_account_code"])
    ):
        pay_acc = primary_payment_account(email_body)
        if pay_acc and len(pay_acc) >= 12:
            if out["old_account_code"] != NULL:
                out["new_account_code"] = pay_acc
            else:
                out["old_account_code"] = pay_acc
                out["new_account_code"] = NULL

    if out["old_account_code"] == NULL and out["new_account_code"] != NULL:
        if not ACCOUNT_CHANGE.search(email_body):
            out["old_account_code"] = out["new_account_code"]
            out["new_account_code"] = NULL
        else:
            pair = account_pair_from_body(email_body)
            if pair:
                out["old_account_code"], out["new_account_code"] = pair

    if IBAN_RE.fullmatch(out["payee_name"]):
        main = email_body.split("-----Original Message-----")[0]
        for verb in (
            r"pay\s+",
            r"send\s+(?:GBP|USD|EUR|CHF)\s+[\d,.]+\s+to\s+",
            r"remit\s+(?:GBP|USD|EUR|CHF)\s+[\d,.]+\s+to\s+",
            r"settle\s+(?:GBP|USD|EUR|CHF)\s+[\d,.]+\s+with\s+",
        ):
            m = re.search(verb + r"(?P<payee>.+?)(?=\s+(?:EUR|USD|GBP|CHF|IBAN|account|on\s|by\s|\.\s))", main, re.I)
            if m:
                out["payee_name"] = scrub_payee_name(m.group("payee"))
                break

    return out


def build_user_prompt(email_body: str, email_id: str) -> str:
    return (
        f"email_id: {email_id}\n\n"
        f"email_body:\n{email_body}\n\n"
        "Extract all payment requests from this email."
    )


def parse_and_validate(content: str, email_body: str) -> list[dict[str, str]]:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence:
        text = fence.group(1).strip()
    data = json.loads(text)
    if isinstance(data, dict) and "payments" in data:
        items = data["payments"]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]

    rows: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        draft = {field: NULL for field in FIELDNAMES}
        for field in FIELDNAMES:
            if field in item and item[field] is not None:
                s = str(item[field]).strip()
                draft[field] = NULL if s == "" or s.lower() == "null" else s
        if draft["amount"]:
            draft["amount"] = draft["amount"].replace(",", "")
        finalized = finalize_payment_row(draft, email_body)
        try:
            rows.append(PaymentRow.model_validate(finalized).to_csv_row())
        except ValidationError as exc:
            raise ValueError(f"Pydantic validation failed: {exc}") from exc
    if not rows:
        raise ValueError("No payment rows after validation")
    return rows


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
        if exc.code == 429:
            raise RateLimitError(f"OpenRouter HTTP 429: {err_body}") from exc
        raise RuntimeError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc

    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError(f"OpenRouter returned no choices: {result}")
    content = choices[0]["message"]["content"]
    parsed = parse_and_validate(content, email_body)
    if not parsed:
        raise RuntimeError(f"No payment rows parsed for {email_id}: {content[:500]}")
    return parsed


def call_openrouter_with_rate_limit_retry(
    api_key: str,
    model: str,
    email_body: str,
    email_id: str,
    rate_limit_wait: float,
) -> list[dict[str, str]]:
    while True:
        try:
            return call_openrouter(api_key, model, email_body, email_id)
        except RateLimitError:
            print(
                f"  rate limited on {email_id}, waiting {int(rate_limit_wait)}s before retry...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(rate_limit_wait)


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


def load_completed_email_ids() -> set[str]:
    completed: set[str] = set()
    if CHECKPOINT_FILE.exists():
        try:
            data = json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))
            completed.update(data.get("completed", []))
        except json.JSONDecodeError:
            pass
    if OUTPUT_CSV.exists():
        with OUTPUT_CSV.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames and "email_id" in reader.fieldnames:
                for row in reader:
                    eid = row.get("email_id", "").strip()
                    if eid:
                        completed.add(eid)
    return completed


def save_checkpoint(completed: set[str]) -> None:
    CHECKPOINT_FILE.write_text(
        json.dumps({"completed": sorted(completed)}, indent=2) + "\n",
        encoding="utf-8",
    )


def ensure_output_header() -> None:
    if OUTPUT_CSV.exists():
        with OUTPUT_CSV.open(newline="", encoding="utf-8") as f:
            first = f.readline()
        if first.strip():
            return
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES).writeheader()


def append_payments(email_id: str, rows: list[dict[str, str]]) -> None:
    ensure_output_header()
    with OUTPUT_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES)
        for row in rows:
            writer.writerow({"email_id": email_id, **row})


def write_payments_test(email_id: str, rows: list[dict[str, str]]) -> None:
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({"email_id": email_id, **row})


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
        help="With --test, overwrite payments.csv with this one email",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_INTER_EMAIL_DELAY,
        help=f"Seconds to wait between emails (default: {DEFAULT_INTER_EMAIL_DELAY})",
    )
    parser.add_argument(
        "--rate-limit-wait",
        type=float,
        default=DEFAULT_RATE_LIMIT_WAIT,
        help=f"Seconds to wait before retrying after HTTP 429 (default: {DEFAULT_RATE_LIMIT_WAIT})",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Clear checkpoint and payments.csv before a full run",
    )
    args = parser.parse_args()

    api_key = require_env("OPENROUTER_API_KEY")
    model = require_env("OPENROUTER_MODEL")
    emails = load_emails()

    if args.test:
        match = next((e for e in emails if e["email_id"] == args.test), None)
        if not match:
            sys.exit(f"Unknown email_id: {args.test}")
        rows = call_openrouter_with_rate_limit_retry(
            api_key, model, match["email_body"], match["email_id"], args.rate_limit_wait
        )
        print(json.dumps(rows, indent=2))
        if args.write:
            write_payments_test(match["email_id"], rows)
            print(f"Wrote {len(rows)} row(s) to {OUTPUT_CSV.name}", file=sys.stderr)
        return

    if args.reset:
        if OUTPUT_CSV.exists():
            OUTPUT_CSV.unlink()
        if CHECKPOINT_FILE.exists():
            CHECKPOINT_FILE.unlink()

    if OUTPUT_CSV.exists() and not CHECKPOINT_FILE.exists():
        with OUTPUT_CSV.open(newline="", encoding="utf-8") as f:
            headers = next(csv.reader(f), [])
        if "email_id" not in headers:
            sys.exit(
                "payments.csv has no email_id column (old format). "
                "Run with --reset once to rebuild with resume support."
            )

    completed = load_completed_email_ids()
    failures: list[str] = []
    total_payments = 0

    pending = [e for e in emails if e["email_id"] not in completed]
    if completed:
        print(
            f"Resuming: {len(completed)} email(s) already done, {len(pending)} remaining.",
            file=sys.stderr,
        )

    for i, email in enumerate(pending, 1):
        eid = email["email_id"]
        print(
            f"[{i}/{len(pending)}] {eid} (overall {len(completed) + i}/{len(emails)})...",
            file=sys.stderr,
            flush=True,
        )
        try:
            rows = call_openrouter_with_rate_limit_retry(
                api_key, model, email["email_body"], eid, args.rate_limit_wait
            )
            append_payments(eid, rows)
            completed.add(eid)
            save_checkpoint(completed)
            total_payments += len(rows)
        except Exception as exc:  # noqa: BLE001 — log and continue batch
            failures.append(f"{eid}: {exc}")
            print(f"  failed: {exc}", file=sys.stderr)

        if i < len(pending):
            time.sleep(args.delay)

    print(f"Finished batch. {len(completed)}/{len(emails)} emails in checkpoint.")
    print(f"Appended {total_payments} payment row(s) this run to {OUTPUT_CSV.name}.")
    if failures:
        print(f"Failures ({len(failures)}):")
        for msg in failures[:25]:
            print(f"  {msg}")


if __name__ == "__main__":
    main()