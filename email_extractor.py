#!/usr/bin/env python3
"""Extract structured payment fields from client payment email exports via OpenRouter."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent
ENV_FILE = WORKDIR / ".env"

INPUT_CSVS = [
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026).csv",
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026) 2.csv",
]
OUTPUT_CSV = WORKDIR / "payments.csv"

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-4o-mini"

NULL = "null"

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
- currency: GBP, USD, EUR, or CHF
- payment_date: YYYY-MM-DD when a specific date is requested, otherwise the literal string null
- sort_code: UK sort code if present (e.g. 20-45-11), otherwise null
- old_account_code: superseded account / IBAN / account number when mentioned, or the account to pay when there is no account change; otherwise null
- new_account_code: replacement account when the email says to use a new account instead of an old one; otherwise the literal string null

Rules:
- If one email requests two payments, return two array elements.
- When only one account is given and no old/new change is described, set new_account_code to null and put the paying account in old_account_code.
- When both old and new accounts appear, fill both fields.
- Missing payment date or sort code must be null (lowercase, unquoted in JSON becomes string "null" in output values).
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


def get_api_key() -> str:
    load_dotenv()
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        sys.exit(
            "OPENROUTER_API_KEY is not set. Add it to .env (see .gitignore; never commit the key)."
        )
    return key


def build_user_prompt(email_body: str, email_id: str) -> str:
    return (
        f"email_id: {email_id}\n\n"
        f"email_body:\n{email_body}\n\n"
        "Extract all payment requests from this email."
    )


def parse_json_response(content: str) -> list[dict[str, str]]:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence:
        text = fence.group(1).strip()
    data = json.loads(text)
    if isinstance(data, dict) and "payments" in data:
        data = data["payments"]
    if not isinstance(data, list):
        data = [data]

    rows: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        row = {field: NULL for field in FIELDNAMES}
        for field in FIELDNAMES:
            if field not in item:
                continue
            val = item[field]
            if val is None:
                row[field] = NULL
            else:
                s = str(val).strip()
                row[field] = NULL if s == "" or s.lower() == "null" else s
        if row["amount"]:
            row["amount"] = row["amount"].replace(",", "")
        rows.append(row)
    return rows


def call_openrouter(api_key: str, email_body: str, email_id: str, model: str) -> list[dict[str, str]]:
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(email_body, email_id)},
        ],
        "response_format": {"type": "json_object"},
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
        with urllib.request.urlopen(request, timeout=120) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc

    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError(f"OpenRouter returned no choices: {result}")
    content = choices[0]["message"]["content"]
    parsed = parse_json_response(content)
    if not parsed:
        raise RuntimeError(f"No payment rows parsed for {email_id}: {content[:500]}")
    return parsed


def load_emails() -> list[dict[str, str]]:
    seen: set[str] = set()
    emails: list[dict[str, str]] = []
    for path in INPUT_CSVS:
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
        help="Extract a single email (e.g. EM-00021) and print JSON; does not write payments.csv unless --write",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="With --test, also write this one row set to payments.csv",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL),
        help=f"OpenRouter model id (default: {DEFAULT_MODEL})",
    )
    args = parser.parse_args()

    api_key = get_api_key()
    emails = load_emails()

    if args.test:
        match = next((e for e in emails if e["email_id"] == args.test), None)
        if not match:
            sys.exit(f"Unknown email_id: {args.test}")
        rows = call_openrouter(api_key, match["email_body"], match["email_id"], args.model)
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
            payments.extend(call_openrouter(api_key, email["email_body"], eid, args.model))
        except Exception as exc:  # noqa: BLE001 — log and continue batch
            failures.append(f"{eid}: {exc}")
            print(f"  failed: {exc}", file=sys.stderr)

    write_payments(payments)
    print(f"Processed {len(emails)} unique emails.")
    print(f"Wrote {len(payments)} payment rows to {OUTPUT_CSV.name}.")
    if failures:
        print(f"Failures ({len(failures)}):")
        for msg in failures[:25]:
            print(f"  {msg}")


if __name__ == "__main__":
    main()