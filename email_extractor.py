#!/usr/bin/env python3
"""Extract structured payment fields from client payment email exports."""

from __future__ import annotations

import csv
import re
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent

INPUT_CSVS = [
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026).csv",
    WORKDIR / "Client Payment Emails, Shared Operations Inbox Export (Sep–Nov 2026) 2.csv",
]
OUTPUT_CSV = WORKDIR / "payments.csv"

NULL = "null"

CURRENCIES = r"(?:GBP|USD|EUR|CHF)"
AMOUNT = r"[\d,]+\.\d{2}"

# Split the instruction part of the body into separate payment clauses.
CLAUSE_SPLIT = re.compile(
    r"\.\s+(?=(?:Also send|Dataform Labs also needs)\b)",
    re.IGNORECASE,
)

PAYEE_CURRENCY_AMOUNT = re.compile(
    rf"(?:please\s+|kindly\s+|bitte\s+)?(?:pay|process|release)\s+"
    rf"(?P<payee>.+?)\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})",
    re.IGNORECASE,
)
SEND_CURRENCY_TO = re.compile(
    rf"(?:please\s+|bitte\s+|guten tag\.\s+)?(?:send|fund)\s+"
    rf"(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:account|at\s|on\s|by\s|IBAN|using\s|\.\s|sort\s)|$)",
    re.IGNORECASE,
)
ALSO_SEND = re.compile(
    rf"also send\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:account|on\s|\.\s)|$)",
    re.IGNORECASE,
)
ALSO_NEEDS = re.compile(
    rf"(?P<payee>[\w &]+?)\s+also needs\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+"
    rf"(?P<account>\d{{4}}-\d{{3}}-\d{{4}})",
    re.IGNORECASE,
)
REMIT_CURRENCY_TO = re.compile(
    rf"please\s+remit\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:at\s|account|on\s|by\s|IBAN|\.\s)|$)",
    re.IGNORECASE,
)
REMIT_PAYEE_AMOUNT = re.compile(
    rf"please\s+remit\s+(?P<payee>.+?)\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})",
    re.IGNORECASE,
)
SETTLE_PAYEE = re.compile(
    rf"please\s+settle\s+(?P<payee>.+?)\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})",
    re.IGNORECASE,
)
SETTLE_WITH = re.compile(
    rf"please\s+settle\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+with\s+(?P<payee>.+?)"
    rf"(?=\s+to\s+account|\s+at\s+|\s+on\s+|\.\s|$)",
    re.IGNORECASE,
)
WIRE_TO = re.compile(
    rf"(?:please\s+)?wire\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:account|on\s|\.\s)|$)",
    re.IGNORECASE,
)
BONJOUR_REMIT = re.compile(
    rf"bonjour\.\s+please\s+remit\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:IBAN|on\s|\.\s)|$)",
    re.IGNORECASE,
)
CURRENCY_TO_PAYEE = re.compile(
    rf"(?:please|kindly)\s+(?:process|release|transfer)\s+"
    rf"(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:account|at\s|on\s|by\s|IBAN|distribution\s|Clearing\s|\.\s)|$)",
    re.IGNORECASE,
)
SETTLE_TO = re.compile(
    rf"please\s+settle\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:at\s|on\s|using\s|IBAN|\.\s)|$)",
    re.IGNORECASE,
)
FUND_PAYEE = re.compile(
    rf"please\s+fund\s+(?P<payee>.+?)\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+"
    rf"(?=\s*(?:account|IBAN|[A-Z]{{2}}\d{{2}})|\d{{4}})",
    re.IGNORECASE,
)
MERCI_PAYER = re.compile(
    rf"merci de payer\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+to\s+(?P<payee>.+?)"
    rf"(?=\s+(?:IBAN|on\s|\.\s)|$)",
    re.IGNORECASE,
)
SEND_FOR_PAYEE = re.compile(
    rf"please\s+send\s+(?P<currency>{CURRENCIES})\s+(?P<amount>{AMOUNT})\s+for\s+(?P<payee>.+?)"
    rf"\s+on\s+(?P<payment_date>20\d{{2}}-\d{{2}}-\d{{2}})\s+to\s+new\s+account\s+"
    rf"(?P<iban>(?:GB|DE|FR|IE|IT|GR|CH|NO|NL)\d{{2}}(?:\s*[A-Z0-9])+)",
    re.IGNORECASE,
)

PAYMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    PAYEE_CURRENCY_AMOUNT,
    FUND_PAYEE,
    CURRENCY_TO_PAYEE,
    SEND_CURRENCY_TO,
    ALSO_SEND,
    ALSO_NEEDS,
    REMIT_CURRENCY_TO,
    REMIT_PAYEE_AMOUNT,
    SETTLE_PAYEE,
    SETTLE_TO,
    SETTLE_WITH,
    WIRE_TO,
    BONJOUR_REMIT,
    MERCI_PAYER,
    SEND_FOR_PAYEE,
)

DATE_ON = re.compile(r"\bon\s+(20\d{2}-\d{2}-\d{2})\b", re.IGNORECASE)
DATE_BY = re.compile(r"\bby\s+(20\d{2}-\d{2}-\d{2})\b", re.IGNORECASE)

SORT_CODE = re.compile(r"\bsort\s+(\d{2}-\d{2}-\d{2})\b", re.IGNORECASE)

IBAN = re.compile(
    r"\b((?:GB|DE|FR|IE|IT|GR|CH|NO|NL)\d{2}(?:\s*[A-Z0-9]){4,})\b",
    re.IGNORECASE,
)

HYPHEN_ACCOUNT = re.compile(r"\b(\d{4}-\d{3}-\d{4})\b")

UK_SPACE_ACCOUNT = re.compile(
    r"\baccount\s+(\d{4}\s+\d{4})(?:\s+sort\s+\d{2}-\d{2}-\d{2})?",
    re.IGNORECASE,
)

INSTEAD_OF = re.compile(
    r"use\s+(?:account\s+)?(?P<new>[\d\-A-Z\s]+?)\s+instead\s+of\s+(?P<old>[\d\-A-Z\s]+?)(?:\s|\.|,)",
    re.IGNORECASE,
)
REPLACE_WITH = re.compile(
    r"replace\s+(?:account\s+)?(?P<old>[\d\-A-Z\s]+?)\s+with\s+(?P<new>[\d\-A-Z\s]+?)(?:\s|\.|,)",
    re.IGNORECASE,
)
REPLACED_BY = re.compile(
    r"(?:former|previous)\s+account\s+(?P<old>[\d\-A-Z\s]+?)\s+(?:has\s+)?(?:been\s+)?(?:replaced|closed)\s*(?:by|\.)\s*(?:please\s+(?:use|remit\s+to)\s+)?(?P<new>[\d\-A-Z\s]+?)(?:\s|\.|,)",
    re.IGNORECASE,
)
PREVIOUS_NEW = re.compile(
    r"previous\s+account\s+(?P<old>[\d\-A-Z\s]+?)\s+has\s+closed\.\s+Please\s+use\s+(?P<new>[\d\-A-Z\s]+)",
    re.IGNORECASE,
)
FORMER_IBAN = re.compile(
    r"former\s+IBAN\s+(?P<old>[A-Z0-9\s]+?)\s+should\s+no\s+longer",
    re.IGNORECASE,
)
PRIOR_DISCONTINUED = re.compile(
    r"prior\s+account\s+(?P<old>[A-Z0-9\s]+?)\s+is\s+discontinued\.\s+Use\s+(?P<new>[A-Z0-9\s]+?)(?:\s|\.)",
    re.IGNORECASE,
)
OLD_NEW_ACCOUNTS = re.compile(
    r"Old\s+account\s+(?P<old>[\d\-A-Z\s]+?)\s+is\s+retired\.\s+New\s+account\s+(?P<new>[\d\-A-Z\s]+?)\s+applies",
    re.IGNORECASE,
)
REPLACES_SAVED = re.compile(
    r"replaces\s+our\s+saved\s+supplier\s+account\s+(?P<old>[\d\-A-Z\s]+)",
    re.IGNORECASE,
)
USING_NEW = re.compile(r"\busing\s+new\s+account\s+(?P<new>[\d\-A-Z\s]+)", re.IGNORECASE)
NEW_IBAN_THREAD = re.compile(
    r"Previous\s+IBAN\s+(?P<old>[A-Z0-9\s]+?)\s+is\s+closed\.\s+New\s+IBAN\s+(?P<new>[A-Z0-9\s]+?)(?:\s|\.)",
    re.IGNORECASE,
)
THREAD_PAYROLL_ACCOUNT = re.compile(
    r"Please\s+fund\s+(?:GBP|USD|EUR|CHF)\s+[\d,]+\.\d{2}\s+to\s+.+?\s+account\s+"
    r"(?P<old>(?:GB|DE|FR|IE|IT|GR|CH|NO|NL)\d{2}(?:\s*[A-Z0-9])+)",
    re.IGNORECASE,
)


def normalize_account(raw: str) -> str:
    raw = re.sub(r"\s+on\s+20\d{2}(?:-\d{2}-\d{2})?.*$", "", raw, flags=re.I)
    return re.sub(r"\s+", " ", raw.strip())


def find_payment_date(text: str) -> str:
    if re.search(r"no\s+fixed\s+value\s+date", text, re.IGNORECASE):
        return NULL
    m = DATE_ON.search(text)
    if m:
        return m.group(1)
    m = DATE_BY.search(text)
    if m:
        return m.group(1)
    return NULL


def extract_accounts_from_clause(clause: str, full_body: str) -> tuple[str, str, str]:
    """Return (sort_code, old_account_code, new_account_code)."""
    sort_code = NULL
    sm = SORT_CODE.search(clause)
    if sm:
        sort_code = sm.group(1)

    old_acc: str | None = None
    new_acc: str | None = None

    search_text = full_body
    for pattern in (
        INSTEAD_OF,
        REPLACE_WITH,
        OLD_NEW_ACCOUNTS,
        PREVIOUS_NEW,
        REPLACED_BY,
        PRIOR_DISCONTINUED,
        NEW_IBAN_THREAD,
        REPLACES_SAVED,
        USING_NEW,
    ):
        m = pattern.search(search_text)
        if m:
            if "new" in m.groupdict() and m.group("new"):
                new_acc = normalize_account(m.group("new"))
            if "old" in m.groupdict() and m.group("old"):
                old_acc = normalize_account(m.group("old"))
            break

    former = FORMER_IBAN.search(search_text)
    if former and not old_acc:
        old_acc = normalize_account(former.group("old"))
        iban_in_clause = IBAN.search(clause)
        if iban_in_clause and not new_acc:
            new_acc = normalize_account(iban_in_clause.group(1))

    payment_account: str | None = None
    if sm and UK_SPACE_ACCOUNT.search(clause):
        payment_account = normalize_account(UK_SPACE_ACCOUNT.search(clause).group(1))
    else:
        m = IBAN.search(clause)
        if m:
            payment_account = normalize_account(m.group(1))
        else:
            m = re.search(r"\baccount\s+(\d{4}-\d{3}-\d{4})\b", clause, re.I)
            if m:
                payment_account = m.group(1)
            else:
                m = re.search(r"\bto\s+(\d{4}-\d{3}-\d{4})\b", clause, re.I)
                if m:
                    payment_account = m.group(1)
                else:
                    m = HYPHEN_ACCOUNT.search(clause)
                    if m:
                        payment_account = m.group(1)

    if new_acc or old_acc:
        if new_acc is None and payment_account:
            new_acc = payment_account
        return sort_code, old_acc or NULL, new_acc or NULL

    if payment_account:
        return sort_code, payment_account, NULL
    return sort_code, NULL, NULL


def clean_payee(payee: str) -> str:
    payee = re.sub(r"\s+", " ", payee.strip())
    payee = re.sub(r"^(?:the\s+)?", "", payee, flags=re.I)
    payee = re.sub(r"\s+(?:at|on|using|account|IBAN)\s*$", "", payee, flags=re.I)
    payee = re.sub(r"\s+with\s*$", "", payee, flags=re.I)
    return payee.strip(" .,")


def extract_clauses(body: str) -> list[str]:
    main = body.split("-----Original Message-----")[0].strip()
    parts = CLAUSE_SPLIT.split(main)
    clauses: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        clauses.append(part)
    return clauses


def parse_clause(clause: str, full_body: str) -> dict[str, str] | None:
    for pattern in PAYMENT_PATTERNS:
        m = pattern.search(clause)
        if not m:
            continue
        payee = clean_payee(m.group("payee"))
        currency = m.group("currency").upper()
        amount = m.group("amount").replace(",", "")
        if pattern is SEND_FOR_PAYEE:
            payment_date = m.group("payment_date")
            new_acc = normalize_account(m.group("iban"))
            old_m = THREAD_PAYROLL_ACCOUNT.search(full_body)
            old_acc = normalize_account(old_m.group("old")) if old_m else NULL
            sort_code = NULL
        else:
            payment_date = find_payment_date(clause)
            clause_for_accounts = clause
            if pattern is ALSO_NEEDS and "account" in m.groupdict():
                clause_for_accounts = f"{clause} account {m.group('account')}"
            sort_code, old_acc, new_acc = extract_accounts_from_clause(
                clause_for_accounts, full_body
            )

        return {
            "payee_name": payee,
            "amount": amount,
            "currency": currency,
            "payment_date": payment_date,
            "sort_code": sort_code,
            "old_account_code": old_acc,
            "new_account_code": new_acc,
        }
    return None


def extract_from_body(body: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for clause in extract_clauses(body):
        row = parse_clause(clause, body)
        if row:
            rows.append(row)
    return rows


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


def main() -> None:
    emails = load_emails()
    fieldnames = [
        "payee_name",
        "amount",
        "currency",
        "payment_date",
        "sort_code",
        "old_account_code",
        "new_account_code",
    ]
    payments: list[dict[str, str]] = []
    failures: list[str] = []

    for email in emails:
        extracted = extract_from_body(email["email_body"])
        if not extracted:
            failures.append(email["email_id"])
        payments.extend(extracted)

    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(payments)

    print(f"Processed {len(emails)} unique emails from {len(INPUT_CSVS)} CSV files.")
    print(f"Wrote {len(payments)} payment rows to {OUTPUT_CSV.name}.")
    if failures:
        print(f"Failed to extract from {len(failures)} emails: {', '.join(failures[:20])}")


if __name__ == "__main__":
    main()