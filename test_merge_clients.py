from contextlib import redirect_stdout
from io import StringIO
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from merge_clients import encode_json, fetch_page, fetch_source, merge_clients, normalize_email
from merge_clients import main, normalize_phone, write_result


def crm(key, name, phone="", email="", amount=1, updated="2026-10-01T10:00:00Z", status="active"):
    return {
        "id": key, "name": name, "phone": phone, "email": email,
        "amount": amount, "updated_at": updated, "status": status,
    }


def erp(key, name, phones=(), emails=(), amount=1, updated="2026-10-01T10:00:00Z"):
    return {
        "code": key, "full_name": name, "contacts": {"phones": list(phones), "emails": list(emails)},
        "balance": amount, "changed": updated,
    }


class ContactNormalizationTest(unittest.TestCase):
    def test_phone(self):
        for value in ("8 (916) 000-00-01", "79160000001", "+7 916 000 00 01", "9160000001"):
            with self.subTest(value=value):
                self.assertEqual(normalize_phone(value), "+79160000001")
        for value in ("", "123", "+89160000001", "+49160000001", "+79160000001 доб. 7", "letters"):
            with self.subTest(value=value):
                self.assertIsNone(normalize_phone(value))

    def test_email(self):
        self.assertEqual(normalize_email(" Name+tag@EXAMPLE.TEST "), "name+tag@example.test")
        for value in ("", "invalid", "a@b", "a@@x.test", "a..b@x.test", "x@-abc.test"):
            with self.subTest(value=value):
                self.assertIsNone(normalize_email(value))


class MergeTest(unittest.TestCase):
    def test_transitive_erp_contacts_latest_name_and_exact_sum(self):
        customers = [
            crm("1", "Алексей", phone="89160000001", amount="100.10",
                updated="2026-10-02T09:00:00Z"),
            crm("2", "А. Пример", email="ALT@EXAMPLE.TEST", amount="0.20",
                updated="2026-10-02T13:00:00+05:00"),
        ]
        balances = [erp("1", "Алексей Пример", phones=["+79160000002", "+79160000001"],
                        emails=["main@example.test", "alt@example.test"], amount="0.30",
                        updated="2026-10-02T08:30:00Z")]
        result, service = merge_clients(customers, balances)
        self.assertFalse(service)
        self.assertEqual(result["clients"], [{
            "name": "Алексей",
            "phones": ["+79160000001", "+79160000002"],
            "emails": ["alt@example.test", "main@example.test"],
            "amount": Decimal("100.60"),
            "sources": ["crm", "erp"],
        }])
        self.assertEqual(result["stats"], {
            "crm_fetched": 2, "erp_fetched": 1, "records_dropped": 0,
            "duplicates_merged": 2, "unique_clients": 1,
        })

    def test_first_filter_counts_each_record_once(self):
        customers = [
            crm("1", "Spam", email="spam@example.test", status="spam"),
            crm("2", "No contacts", phone="123", email="invalid"),
            crm("3", "Spam with no contacts", status="spam"),
            crm("4", "Valid", email="customer@example.test"),
        ]
        balances = [erp("1", "Bad phone", phones=["invalid"])]
        result, _ = merge_clients(customers, balances)
        self.assertEqual(result["stats"], {
            "crm_fetched": 4, "erp_fetched": 1, "records_dropped": 4,
            "duplicates_merged": 0, "unique_clients": 1,
        })

    def test_overlapping_service_contacts_and_service_only_record(self):
        phone = "+74950000000"
        email = "shared@example.test"
        customers = [
            crm("1", "Анна Один", phone=phone, email="a@example.test"),
            crm("2", "Только общий телефон", phone=phone),
        ]
        balances = [
            erp("1", "Борис Два", phones=[phone, "+79160000001"], emails=[email]),
            erp("2", "Вера Три", phones=[phone, "+79160000002"], emails=[email]),
            erp("3", "Глеб Четыре", phones=["+79160000003"], emails=[email]),
        ]
        result, service = merge_clients(customers, balances)
        self.assertEqual(set(service), {("phones", phone), ("emails", email)})
        self.assertEqual([len(witnesses) for witnesses in service.values()], [3, 3])
        self.assertEqual(result["stats"]["unique_clients"], 5)
        self.assertEqual(result["stats"]["records_dropped"], 0)
        self.assertEqual(result["stats"]["duplicates_merged"], 0)
        for client in result["clients"]:
            self.assertNotIn(phone, client["phones"])
            self.assertNotIn(email, client["emails"])
        client = next(client for client in result["clients"] if client["name"] == "Только общий телефон")
        self.assertEqual(client["phones"], [])
        self.assertEqual(client["emails"], [])

    def test_frequent_contact_of_one_person(self):
        email = "alex@example.test"
        customers = [
            crm("1", "Алексей Пример", phone="+79160000001", email=email),
            crm("2", "Пример Алексей (актуально)", phone="+79160000002", email=email),
        ]
        balances = [erp("1", "Пример А.", phones=["+79160000003"], emails=[email])]
        result, service = merge_clients(customers, balances)
        self.assertEqual(service, {})
        self.assertEqual(result["clients"][0]["emails"], [email])
        self.assertEqual(result["stats"]["duplicates_merged"], 2)

    def test_amount_filter_preserves_duplicate_count(self):
        customers = [
            crm("1", "Small", email="small@example.test", amount="0.20"),
            crm("2", "Large", email="large@example.test", amount="1.00"),
        ]
        balances = [erp("1", "Small", emails=["small@example.test"], amount="0.20")]
        result, _ = merge_clients(customers, balances, include_amount=lambda amount: amount >= 1)
        self.assertEqual(result["stats"]["duplicates_merged"], 1)
        self.assertEqual(result["stats"]["unique_clients"], 1)
        self.assertEqual(result["clients"][0]["name"], "Large")

    def test_cli_amount_floor_after_transitive_merge(self):
        customers = [
            crm("1", "Combined", phone="+79160000001", amount="81.10"),
            crm("2", "Combined", email="combined@example.test", amount="59.90"),
            crm("3", "Below", email="below@example.test", amount="100.00"),
            crm("4", "Above", email="above@example.test", amount="200.01"),
            crm("5", "Exact", email="exact@example.test", amount="200"),
            crm("6", "Spam", email="spam@example.test", amount="1000", status="spam"),
        ]
        balances = [
            erp("1", "Combined", phones=["+79160000001"], emails=["combined@example.test"],
                amount="59.00"),
            erp("2", "Below", emails=["below@example.test"], amount="99.99"),
        ]
        with TemporaryDirectory() as directory:
            output = Path(directory) / "result.json"
            with (
                patch.dict("os.environ", {"OOOBS_AUTH_TOKEN": "test-token"}),
                patch("merge_clients.fetch_source", side_effect=[customers, balances]),
                patch("sys.argv", ["merge_clients.py", "--output", str(output)]),
                redirect_stdout(StringIO()),
            ):
                main()
            result = json.loads(output.read_bytes(), parse_float=Decimal)

        self.assertEqual({client["name"]: client["amount"] for client in result["clients"]}, {
            "Above": Decimal("200.01"),
            "Combined": Decimal("200.00"),
            "Exact": Decimal("200"),
        })
        self.assertEqual(result["stats"], {
            "crm_fetched": 6, "erp_fetched": 2, "records_dropped": 1,
            "duplicates_merged": 3, "unique_clients": 3,
        })

    def test_exact_json_and_idempotent_file(self):
        amount = Decimal("123456789012345678901234567890.01001")
        customers = [
            crm("2", "Алексей", email="a@example.test", amount="0.00002"),
            crm("1", "Алексей", email="a@example.test", amount=amount),
        ]
        first, _ = merge_clients(customers, [])
        second, _ = merge_clients(list(reversed(customers)), [])
        parsed = json.loads(encode_json(first), parse_float=Decimal)
        self.assertEqual(parsed["clients"][0]["amount"], Decimal("123456789012345678901234567890.01003"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dist" / "result.json"
            write_result(path, first)
            content = path.read_bytes()
            write_result(path, second)
            self.assertEqual(path.read_bytes(), content)


class FetchTest(unittest.TestCase):
    def test_fetch_all_pages_and_check_total(self):
        pages = [
            {"page": 1, "total_pages": 2, "total": 2, "items": [{"id": "1"}]},
            {"page": 2, "total_pages": 2, "total": 2, "items": [{"id": "2"}]},
        ]
        with patch("merge_clients.fetch_page", side_effect=pages) as fetch:
            self.assertEqual(fetch_source("crm", "test-token"), [{"id": "1"}, {"id": "2"}])
            self.assertEqual([call.args[1] for call in fetch.call_args_list], [1, 2])
        pages[1]["items"] = []
        with patch("merge_clients.fetch_page", side_effect=pages):
            with self.assertRaisesRegex(ValueError, "fetched 1 records, expected 2"):
                fetch_source("crm", "test-token")

    def test_retry_temporary_http_errors(self):
        response = HTTPError("https://example.test", 503, "unavailable", {}, None)
        with patch("merge_clients.urlopen", side_effect=response) as open_url:
            with patch("merge_clients.sleep") as wait:
                with self.assertRaisesRegex(ValueError, "HTTP 503"):
                    fetch_page("crm", 1, "test-token")
                self.assertEqual(open_url.call_count, 3)
                self.assertEqual([call.args for call in wait.call_args_list], [(1,), (2,)])


if __name__ == "__main__":
    unittest.main()
