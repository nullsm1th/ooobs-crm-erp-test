"""Merge CRM and ERP clients and write a reproducible UTF-8 JSON result."""

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_ROOT = "https://test.ooobs.ru/api/v3"
Contact = tuple[str, str]


@dataclass(frozen=True)
class Record:
    source: str
    key: str
    name: str
    contacts: frozenset[Contact]
    amount: Decimal
    updated: datetime


class DisjointSet:
    def __init__(self, size: int):
        self.parent = list(range(size))
        self.size = [1] * size

    def find(self, index: int) -> int:
        while self.parent[index] != index:
            self.parent[index] = self.parent[self.parent[index]]
            index = self.parent[index]
        return index

    def union(self, left: int, right: int) -> None:
        left, right = self.find(left), self.find(right)
        if left == right:
            return
        if self.size[left] < self.size[right]:
            left, right = right, left
        self.parent[right] = left
        self.size[left] += self.size[right]


def fetch_page(source: str, page: int, token: str) -> dict:
    request = Request(f"{API_ROOT}/{source}?page={page}")
    request.add_unredirected_header("X-Auth-Token", token)
    for attempt in range(3):
        try:
            with urlopen(request, timeout=12) as response:
                if response.status != 200:
                    raise ValueError(f"{source} page {page}: HTTP {response.status}")
                return json.load(response, parse_float=Decimal)
        except HTTPError as error:
            if attempt == 2 or not (error.code in (408, 429) or 500 <= error.code < 600):
                raise ValueError(f"{source} page {page}: HTTP {error.code}") from error
        except (URLError, OSError, IncompleteRead) as error:
            if attempt == 2:
                raise ValueError(f"{source} page {page}: {error}") from error
        sleep(2**attempt)


def fetch_source(source: str, token: str) -> list[dict]:
    records = []
    seen = set()
    id_field = "id" if source == "crm" else "code"
    page = 1
    while True:
        body = fetch_page(source, page, token)
        numbers = (body["page"], body["total_pages"], body["total"])
        if any(type(number) is not int or number < 0 for number in numbers):
            raise ValueError(f"{source} page {page}: invalid pagination metadata")
        actual_page, page_count, total = numbers
        if page == 1:
            expected_pages, expected_total = page_count, total
        if actual_page != page or (page_count, total) != (expected_pages, expected_total):
            raise ValueError(f"{source} page {page}: inconsistent pagination metadata")
        items = body["items"]
        if not isinstance(items, list):
            raise ValueError(f"{source} page {page}: items must be an array")
        for item in items:
            item_key = item[id_field]
            if item_key in seen:
                raise ValueError(f"{source} page {page}: repeated {id_field} {item_key}")
            seen.add(item_key)
            records.append(item)
        if page >= expected_pages:
            break
        page += 1
    if len(records) != expected_total or (expected_pages == 0 and expected_total != 0):
        raise ValueError(f"{source}: fetched {len(records)} records, expected {expected_total}")
    return records


def normalize_phone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    compact = re.sub(r"[\s().\-\u2010-\u2015]", "", value)
    match = re.fullmatch(r"(?:\+7|[78])?([0-9]{10})", compact)
    return f"+7{match[1]}" if match else None


def normalize_email(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    local, separator, domain = email.partition("@")
    atom = r"[\w!#$%&'*+/=?^`{|}~-]+"
    if not separator or not re.fullmatch(rf"{atom}(?:\.{atom})*", local):
        return None
    try:
        labels = domain.encode("idna").decode("ascii").split(".")
    except UnicodeError:
        return None
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(labels) < 2 or labels[-1].isdigit() or any(
        not re.fullmatch(label, part) for part in labels
    ):
        return None
    return email


def parse_amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise ValueError("amount must be a decimal number")
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("amount must be finite")
    return amount


def normalize_record(source: str, row: dict) -> Record | None:
    if source == "crm":
        if (row.get("status") or "").strip().lower() == "spam":
            return None
        key, name, amount, updated = (row[field] for field in ("id", "name", "amount", "updated_at"))
        phones, emails = [row.get("phone")], [row.get("email")]
    else:
        key, name, amount, updated = (
            row[field] for field in ("code", "full_name", "balance", "changed")
        )
        contacts = row.get("contacts") or {}
        phones, emails = contacts.get("phones") or [], contacts.get("emails") or []
    normalized = frozenset(
        (kind, contact)
        for kind, values, normalize in (
            ("phones", phones, normalize_phone), ("emails", emails, normalize_email)
        )
        for value in values
        if (contact := normalize(value)) is not None
    )
    if not normalized:
        return None
    timestamp = datetime.fromisoformat(updated)
    if timestamp.utcoffset() is None:
        raise ValueError(f"{source} {key}: timestamp must include a time zone")
    return Record(source, str(key), name, normalized, parse_amount(amount), timestamp)


def build_graph(size: int, contacts: dict[Contact, list[int]], excluded: set[Contact]) -> DisjointSet:
    groups = DisjointSet(size)
    for contact, members in contacts.items():
        if contact not in excluded:
            for index in members[1:]:
                groups.union(members[0], index)
    return groups


def name_words(name: str) -> tuple[str, ...]:
    core = re.sub(r"\([^)]*\)", "", name.casefold()).replace("ё", "е")
    return tuple(sorted(re.findall(r"[^\W_]+", core)))


def same_name(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    if left == right:
        return True
    if len(left) != len(right):
        return False
    left_words, right_words = Counter(left), Counter(right)
    if not any(len(word) > 1 for word in left_words & right_words):
        return False
    left_rest = list((left_words - right_words).elements())
    right_rest = list((right_words - left_words).elements())
    if Counter(word[0] for word in left_rest) != Counter(word[0] for word in right_rest):
        return False
    left_full = {word[0] for word in left_rest if len(word) > 1}
    right_full = {word[0] for word in right_rest if len(word) > 1}
    return left_full.isdisjoint(right_full)


def find_service_contacts(
    records: list[Record], occurrences: dict[Contact, list[int]]
) -> dict[Contact, list[tuple[Record, list[Contact]]]]:
    candidates = {contact for contact, members in occurrences.items() if len(members) >= 3}
    # Exclude all candidates from this graph to expose overlapping shared contacts.
    base = build_graph(len(records), occurrences, candidates)
    components = defaultdict(list)
    for index, record in enumerate(records):
        components[base.find(index)].append(record)
    component_names = {
        root: {words for record in group if (words := name_words(record.name))}
        for root, group in components.items()
    }
    service = {}
    for contact in sorted(candidates):
        witnesses = []
        prior_names = set()
        visited = set()
        for index in occurrences[contact]:
            root = base.find(index)
            if root in visited:
                continue
            visited.add(root)
            names = component_names[root]
            private_contacts = sorted(
                {value for record in components[root] for value in record.contacts} - candidates
            )
            if not names or not private_contacts:
                continue
            if any(same_name(name, prior) for name in names for prior in prior_names):
                continue
            prior_names.update(names)
            witnesses.append((records[index], private_contacts))
        if len(witnesses) >= 3:
            service[contact] = witnesses
    return service


def exact_sum(amounts: Iterable[Decimal]) -> Decimal:
    values = list(amounts)
    exponent = min(amount.as_tuple().exponent for amount in values)
    precision = max(amount.adjusted() for amount in values) - min(exponent, 0) + 1
    with localcontext() as context:
        context.prec = max(1, precision) + len(str(len(values)))
        return sum(values, Decimal(0))


def merge_clients(
    crm: list[dict],
    erp: list[dict],
    *,
    include_amount: Callable[[Decimal], bool] | None = None,
) -> tuple[dict, dict[Contact, list[tuple[Record, list[Contact]]]]]:
    records = [
        record
        for source, rows in (("crm", crm), ("erp", erp))
        for row in rows
        if (record := normalize_record(source, row)) is not None
    ]
    records.sort(key=lambda record: (record.source, record.key))
    occurrences = defaultdict(list)
    for index, record in enumerate(records):
        for contact in sorted(record.contacts):
            occurrences[contact].append(index)
    service = find_service_contacts(records, occurrences)
    graph = build_graph(len(records), occurrences, set(service))
    components = defaultdict(list)
    for index, record in enumerate(records):
        components[graph.find(index)].append(record)

    duplicates_merged = len(records) - len(components)
    clients = []
    for group in components.values():
        amount = exact_sum(record.amount for record in group)
        if include_amount is not None and not include_amount(amount):
            continue
        latest = max(group, key=lambda record: record.updated)
        contacts = sorted({contact for record in group for contact in record.contacts} - service.keys())
        clients.append({
            "name": latest.name,
            "phones": [value for kind, value in contacts if kind == "phones"],
            "emails": [value for kind, value in contacts if kind == "emails"],
            "amount": amount,
            "sources": sorted({record.source for record in group}),
        })
    clients.sort(key=lambda client: (
        client["name"].casefold(), client["name"], client["phones"],
        client["emails"], client["sources"], client["amount"],
    ))
    return {
        "clients": clients,
        "stats": {
            "crm_fetched": len(crm),
            "erp_fetched": len(erp),
            "records_dropped": len(crm) + len(erp) - len(records),
            "duplicates_merged": duplicates_merged,
            "unique_clients": len(clients),
        },
    }, service


def encode_json(value: object, depth: int = 0) -> str:
    """Encode the result schema with exact, unquoted JSON decimal numbers."""
    indent = "  " * depth
    nested = indent + "  "
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict) and value:
        fields = [
            f"{nested}{json.dumps(key)}: {encode_json(item, depth + 1)}"
            for key, item in value.items()
        ]
        return "{\n" + ",\n".join(fields) + f"\n{indent}" + "}"
    if isinstance(value, list) and value and isinstance(value[0], dict):
        items = [nested + encode_json(item, depth + 1) for item in value]
        return "[\n" + ",\n".join(items) + f"\n{indent}]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def write_result(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, encoding="utf-8", newline="\n", mode="w", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(encode_json(result) + "\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist/result.json"))
    parser.add_argument("--explain", action="store_true", help="show service-contact evidence on stderr")
    args = parser.parse_args()
    token = os.environ.get("OOOBS_AUTH_TOKEN")
    if not token:
        parser.exit(2, "Set OOOBS_AUTH_TOKEN before running.\n")
    try:
        crm = fetch_source("crm", token)
        erp = fetch_source("erp", token)
        result, service = merge_clients(
            crm, erp, include_amount=lambda amount: amount >= Decimal("200")
        )
        write_result(args.output, result)
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"Could not generate the result: {error}\n")
    print(json.dumps(result["stats"]))
    if args.explain:
        for (_, value), witnesses in service.items():
            print(value, file=sys.stderr)
            for record, contacts in witnesses:
                evidence = ", ".join(contact for _, contact in contacts)
                print(f"  {record.source}/{record.key} {record.name} — {evidence}", file=sys.stderr)


if __name__ == "__main__":
    main()
