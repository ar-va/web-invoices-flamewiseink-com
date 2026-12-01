"""Table tests for app/addresses.py.

Run: python -I -m unittest discover -s tests -p "test_addresses.py"
"""
import os
import random
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import addresses as A  # noqa: E402


class Formats(unittest.TestCase):
    def test_every_country_is_complete(self):
        self.assertEqual(len(A.COUNTRIES), 249)
        self.assertLessEqual(set(A.FORMATS), set(A.COUNTRIES))
        for code in A.COUNTRIES:
            f = A.format_of(code)
            self.assertLessEqual(set(f["order"]), set(A.FIELDS), code)
            self.assertEqual(len(f["order"]), len(set(f["order"])), code)
            self.assertEqual(set(f["labels"]), set(f["order"]), code)
            self.assertTrue(all(f["labels"].values()), code)
            written = set(re.findall(r"\{(\w+)\}", "".join(f["lines"])))
            self.assertEqual(written, set(f["order"]), code)                    # every field is printed, and nothing else

    def test_examples_follow_their_own_rule(self):
        for code in A.FORMATS:
            f = A.format_of(code)
            if f["example"]:
                parts, errors = A.clean({"country": code, "postal": f["example"]})
                self.assertEqual((errors, parts["postal"]), ([], f["example"]), code)

    def test_lists(self):
        self.assertEqual([len(A.format_of(c)["regions"]) for c in ("CA", "US", "AU", "BR", "MX", "IN", "JP", "AE")], [13, 54, 8, 27, 32, 36, 47, 7])
        for code in A.FORMATS:
            values = [v for v, _ in A.format_of(code)["regions"]]
            self.assertEqual(len(values), len(set(values)), code)

    def test_fields_follow_the_country(self):
        names = lambda c: [A.format_of(c)["labels"][k] for k in A.format_of(c)["order"]]        # noqa: E731
        self.assertEqual(names("CA"), ["Street address", "Apartment, suite or unit", "City", "Province or territory", "Postal code"])
        self.assertEqual(names("US")[3:], ["State", "ZIP code"])
        self.assertEqual(names("GB"), ["Street address", "Apartment, suite or unit", "Town or city", "Postcode"])
        self.assertEqual(names("DE")[2:], ["Postal code", "City"])
        self.assertEqual(names("JP")[:3], ["Postal code", "Prefecture", "City or ward"])
        self.assertNotIn("postal", A.format_of("HK")["order"])
        self.assertEqual(A.format_of("SG")["order"], ["line1", "line2", "postal"])
        self.assertEqual(A.format_of("KE")["labels"]["region"], "Province, state or region")     # the rest share one format

    def test_list_for_the_page(self):
        page = A.formats_for_page()
        self.assertEqual(page[""]["order"], list(A.FIELDS))
        self.assertEqual(set(page) - {""}, set(A.FORMATS))
        common, others = A.country_list()
        self.assertEqual([c for c, _ in common], ["CA", "US"])
        self.assertEqual(len(common) + len(others), 249)


class Clean(unittest.TestCase):
    def test_tidies(self):
        parts, errors = A.clean({"country": "CA", "line1": "  1  King St W ", "city": "Toronto", "region": "ontario", "postal": "m5h1a1"})
        self.assertEqual((parts, errors), ({"country": "CA", "line1": "1 King St W", "city": "Toronto", "region": "ON", "postal": "M5H 1A1"}, []))
        for code, typed, want in (("GB", "sw1a1aa", "SW1A 1AA"), ("US", "100011234", "10001-1234"), ("US", "10001", "10001"), ("NL", "1012ab", "1012 AB"),
                                  ("SE", "11122", "111 22"), ("PL", "00001", "00-001"), ("BR", "01310100", "01310-100"), ("JP", "1000001", "100-0001"), ("CA", "M5H-1A1", "M5H 1A1")):
            self.assertEqual(A.clean({"country": code, "postal": typed})[0]["postal"], want)

    def test_says_what_is_wrong(self):
        for code, typed in (("CA", "12345"), ("CA", "D5H 1A1"), ("CA", "M5H 1A"), ("US", "M5H 1A1"), ("US", "1234"), ("GB", "12345"), ("DE", "1234")):
            _, errors = A.clean({"country": code, "postal": typed})
            self.assertEqual(len(errors), 1, (code, typed))
            self.assertTrue(errors[0].startswith("Postal code: ") and A.COUNTRIES[code] in errors[0] and A.format_of(code)["example"] in errors[0])
        self.assertEqual(A.clean({"country": "US", "postal": "x"})[1], ["Postal code: x doesn't look right for United States. It should look like 10001."])
        self.assertEqual(A.clean({"country": "CA", "region": "Texas"})[1], ["Province or territory: pick one from the list."])
        self.assertEqual(A.clean({"country": "ZZ", "city": "X"})[1], ["Country: pick one from the list."])

    def test_everything_is_optional_and_other_countries_are_free(self):
        self.assertEqual(A.clean({}), ({"country": "CA"}, []))
        self.assertEqual(A.clean({"country": "KE", "postal": "anything 123", "region": "Nairobi"})[1], [])
        self.assertEqual(A.clean({"country": "HK", "postal": "999077", "city": "Central"})[0], {"country": "HK", "city": "Central"})   # it has no postal code
        self.assertEqual(len(A.clean({"country": "CA", "city": "x" * 500})[0]["city"]), A.MOST)


class Compose(unittest.TestCase):
    def test_as_written(self):
        for parts, want in (
                ({"country": "CA", "line1": "1 King St W", "line2": "Unit 2", "city": "Toronto", "region": "ON", "postal": "M5H 1A1"}, "1 King St W\nUnit 2\nToronto, ON M5H 1A1"),
                ({"country": "US", "line1": "350 5th Ave", "city": "New York", "region": "NY", "postal": "10118"}, "350 5th Ave\nNew York, NY 10118\nUnited States"),
                ({"country": "GB", "line1": "10 Downing St", "city": "London", "postal": "SW1A 2AA"}, "10 Downing St\nLondon\nSW1A 2AA\nUnited Kingdom"),
                ({"country": "DE", "line1": "Invalidenstr. 1", "city": "Berlin", "postal": "10115"}, "Invalidenstr. 1\n10115 Berlin\nGermany"),
                ({"country": "IT", "line1": "Via Roma 1", "city": "Roma", "region": "RM", "postal": "00184"}, "Via Roma 1\n00184 Roma RM\nItaly"),
                ({"country": "SG", "line1": "1 Raffles Pl", "postal": "048616"}, "1 Raffles Pl\n048616\nSingapore")):
            self.assertEqual(A.compose(parts), want)

    def test_gaps_leave_no_stray_punctuation(self):
        self.assertEqual(A.compose({"country": "CA", "city": "Toronto"}), "Toronto")
        self.assertEqual(A.compose({"country": "CA", "region": "ON", "postal": "M5H 1A1"}), "ON M5H 1A1")
        self.assertEqual(A.compose({"country": "CA", "line1": "1 King", "postal": "M5H 1A1"}), "1 King\nM5H 1A1")
        self.assertEqual(A.compose({"country": "BR", "region": "SP"}), "SP\nBrazil")
        self.assertEqual(A.compose({"country": "CO", "city": "Bogotá", "postal": "110111"}), "Bogotá, 110111\nColombia")
        for c in A.COUNTRIES:
            for f in A.format_of(c)["order"]:
                self.assertNotRegex(A.compose({"country": c, f: "Abc"}), r"(^|\n)[ ,-]|[ ,-](\n|$)|,,|\{")

    def test_recipient_name_comes_first(self):
        parts, errors = A.clean({"country": "JP", "name": " Ken  Ito ", "line1": "1-1 Chiyoda", "city": "Chiyoda", "region": "Tokyo", "postal": "1000001"})
        self.assertEqual(errors, [])
        self.assertEqual(A.compose(parts), "Ken Ito\n1-1 Chiyoda\nChiyoda, Tokyo 100-0001\nJapan")
        self.assertEqual(A.load(A.dump(parts), A.compose(parts)), parts)
        self.assertEqual(A.compose({"country": "CA", "name": "Ken Ito"}), "")               # a name alone isn't an address

    def test_only_a_country_is_no_address(self):
        self.assertEqual(A.compose({"country": "US"}), "")
        self.assertIsNone(A.dump({"country": "US"}))
        self.assertTrue(A.is_blank({"country": "US"}))


class Parse(unittest.TestCase):
    def test_canadian_and_american(self):
        want = {"country": "CA", "line1": "1 King St W", "city": "Toronto", "region": "ON", "postal": "M5H 1A1"}
        for text in ("1 King St W\nToronto, ON M5H 1A1", "1 King St W, Toronto, ON M5H 1A1", "1 King St W\nToronto ON m5h1a1", "1 King St W\nToronto, ON, M5H 1A1\nCanada"):
            self.assertEqual(A.parse(text), want, text)
        self.assertEqual(A.parse("350 5th Ave\nNew York, NY 10118\nUSA"), {"country": "US", "line1": "350 5th Ave", "city": "New York", "region": "NY", "postal": "10118"})

    def test_anything_else_keeps_every_word(self):
        rnd = random.Random(3)
        words = ["12", "rue", "de", "Rivoli", "75001", "Paris", "Unit", "4B", "Toronto", "ON", "M5H", "1A1", "PO", "Box", "77", "c/o", "Ann,"]
        for _ in range(500):
            text = "\n".join(" ".join(rnd.sample(words, rnd.randint(1, 5))) for _ in range(rnd.randint(1, 5)))
            back = A.compose(A.parse(text))
            norm = lambda s: sorted(re.findall(r"[\w/]+", re.sub(r"([A-Z]\d[A-Z]) (\d[A-Z]\d)", r"\1\2", s.upper())))     # noqa: E731
            self.assertEqual(norm(text), norm(back), text)
        self.assertEqual(A.parse("12 rue de Rivoli\n75001 Paris\nFrance"), {"country": "FR", "line1": "12 rue de Rivoli", "line2": "75001 Paris"})
        self.assertEqual(A.parse("rue\nRivoli de 75001")["country"], "CA")
        self.assertEqual(A.parse(""), {"country": "CA"})
        self.assertEqual(A.parse(None), {"country": "CA"})

    def test_saved_fields_when_they_match_the_text(self):
        parts = {"country": "GB", "line1": "Ö 1", "city": "London"}
        self.assertEqual(A.load(A.dump(parts), A.compose(parts)), parts)
        self.assertEqual(A.load(A.dump(parts), "United Kingdom, London; Ö 1"), parts)                      # only written differently
        self.assertEqual(A.load(A.dump(parts), "2 New St\nToronto, ON M5H 1A1")["line1"], "2 New St")     # the text was changed since
        for broken in (None, "", "{", "[]", '{"country": "ZZ"}'):
            self.assertEqual(A.load(broken, "1 King St W\nToronto, ON M5H 1A1")["city"], "Toronto")


if __name__ == "__main__":
    unittest.main()
