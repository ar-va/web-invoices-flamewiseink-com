"""Client addresses: which fields each country has, how they read, and how they're written on an invoice.

Pure functions, no database or web code. An address is a dict with a country code and any of FIELDS.
"""
import json
import re

HOME = "CA"                      # the studio's country: never printed on an invoice
FIELDS = ("line1", "line2", "city", "region", "postal")
NAME = "name"                    # who it's for, when that isn't the client (Ship to)
COMMON = ("CA", "US")            # first in the list
MOST = 300                       # characters in one field

COUNTRIES = {
    "AF": "Afghanistan", "AX": "Åland Islands", "AL": "Albania", "DZ": "Algeria", "AS": "American Samoa", "AD": "Andorra",
    "AO": "Angola", "AI": "Anguilla", "AQ": "Antarctica", "AG": "Antigua and Barbuda", "AR": "Argentina", "AM": "Armenia",
    "AW": "Aruba", "AU": "Australia", "AT": "Austria", "AZ": "Azerbaijan", "BS": "Bahamas", "BH": "Bahrain",
    "BD": "Bangladesh", "BB": "Barbados", "BY": "Belarus", "BE": "Belgium", "BZ": "Belize", "BJ": "Benin", "BM": "Bermuda",
    "BT": "Bhutan", "BO": "Bolivia", "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BV": "Bouvet Island", "BR": "Brazil",
    "IO": "British Indian Ocean Territory", "VG": "British Virgin Islands", "BN": "Brunei", "BG": "Bulgaria",
    "BF": "Burkina Faso", "BI": "Burundi", "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada", "CV": "Cape Verde",
    "BQ": "Caribbean Netherlands", "KY": "Cayman Islands", "CF": "Central African Republic", "TD": "Chad", "CL": "Chile",
    "CN": "China", "CX": "Christmas Island", "CC": "Cocos (Keeling) Islands", "CO": "Colombia", "KM": "Comoros",
    "CD": "Congo (DRC)", "CG": "Congo (Republic)", "CK": "Cook Islands", "CR": "Costa Rica", "CI": "Côte d'Ivoire",
    "HR": "Croatia", "CU": "Cuba", "CW": "Curaçao", "CY": "Cyprus", "CZ": "Czechia", "DK": "Denmark", "DJ": "Djibouti",
    "DM": "Dominica", "DO": "Dominican Republic", "EC": "Ecuador", "EG": "Egypt", "SV": "El Salvador",
    "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia", "SZ": "Eswatini", "ET": "Ethiopia",
    "FK": "Falkland Islands", "FO": "Faroe Islands", "FJ": "Fiji", "FI": "Finland", "FR": "France", "GF": "French Guiana",
    "PF": "French Polynesia", "TF": "French Southern and Antarctic Lands", "GA": "Gabon", "GM": "Gambia", "GE": "Georgia",
    "DE": "Germany", "GH": "Ghana", "GI": "Gibraltar", "GR": "Greece", "GL": "Greenland", "GD": "Grenada",
    "GP": "Guadeloupe", "GU": "Guam", "GT": "Guatemala", "GG": "Guernsey", "GN": "Guinea", "GW": "Guinea-Bissau",
    "GY": "Guyana", "HT": "Haiti", "HM": "Heard and McDonald Islands", "HN": "Honduras", "HK": "Hong Kong", "HU": "Hungary",
    "IS": "Iceland", "IN": "India", "ID": "Indonesia", "IR": "Iran", "IQ": "Iraq", "IE": "Ireland", "IM": "Isle of Man",
    "IL": "Israel", "IT": "Italy", "JM": "Jamaica", "JP": "Japan", "JE": "Jersey", "JO": "Jordan", "KZ": "Kazakhstan",
    "KE": "Kenya", "KI": "Kiribati", "KW": "Kuwait", "KG": "Kyrgyzstan", "LA": "Laos", "LV": "Latvia", "LB": "Lebanon",
    "LS": "Lesotho", "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein", "LT": "Lithuania", "LU": "Luxembourg",
    "MO": "Macao", "MG": "Madagascar", "MW": "Malawi", "MY": "Malaysia", "MV": "Maldives", "ML": "Mali", "MT": "Malta",
    "MH": "Marshall Islands", "MQ": "Martinique", "MR": "Mauritania", "MU": "Mauritius", "YT": "Mayotte", "MX": "Mexico",
    "FM": "Micronesia", "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia", "ME": "Montenegro", "MS": "Montserrat",
    "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar", "NA": "Namibia", "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands",
    "NC": "New Caledonia", "NZ": "New Zealand", "NI": "Nicaragua", "NE": "Niger", "NG": "Nigeria", "NU": "Niue",
    "NF": "Norfolk Island", "KP": "North Korea", "MK": "North Macedonia", "MP": "Northern Mariana Islands", "NO": "Norway",
    "OM": "Oman", "PK": "Pakistan", "PW": "Palau", "PS": "Palestine", "PA": "Panama", "PG": "Papua New Guinea",
    "PY": "Paraguay", "PE": "Peru", "PH": "Philippines", "PN": "Pitcairn Islands", "PL": "Poland", "PT": "Portugal",
    "PR": "Puerto Rico", "QA": "Qatar", "RE": "Réunion", "RO": "Romania", "RU": "Russia", "RW": "Rwanda",
    "SH": "Saint Helena, Ascension & Tristan da Cunha", "KN": "Saint Kitts and Nevis", "LC": "Saint Lucia",
    "MF": "Saint Martin", "VC": "Saint Vincent and the Grenadines", "BL": "Saint-Barthélemy",
    "PM": "Saint-Pierre-et-Miquelon", "WS": "Samoa", "SM": "San Marino", "ST": "São Tomé and Príncipe", "SA": "Saudi Arabia",
    "SN": "Senegal", "RS": "Serbia", "SC": "Seychelles", "SL": "Sierra Leone", "SG": "Singapore", "SX": "Sint Maarten",
    "SK": "Slovakia", "SI": "Slovenia", "SB": "Solomon Islands", "SO": "Somalia", "ZA": "South Africa",
    "GS": "South Georgia and South Sandwich Islands", "KR": "South Korea", "SS": "South Sudan", "ES": "Spain",
    "LK": "Sri Lanka", "SD": "Sudan", "SR": "Suriname", "SJ": "Svalbard and Jan Mayen", "SE": "Sweden", "CH": "Switzerland",
    "SY": "Syria", "TW": "Taiwan", "TJ": "Tajikistan", "TZ": "Tanzania", "TH": "Thailand", "TL": "Timor-Leste", "TG": "Togo",
    "TK": "Tokelau", "TO": "Tonga", "TT": "Trinidad and Tobago", "TN": "Tunisia", "TR": "Türkiye", "TM": "Turkmenistan",
    "TC": "Turks and Caicos Islands", "TV": "Tuvalu", "UG": "Uganda", "UA": "Ukraine", "AE": "United Arab Emirates",
    "GB": "United Kingdom", "US": "United States", "UY": "Uruguay", "UM": "US Outlying Islands", "VI": "US Virgin Islands",
    "UZ": "Uzbekistan", "VU": "Vanuatu", "VA": "Vatican City", "VE": "Venezuela", "VN": "Vietnam", "WF": "Wallis and Futuna",
    "EH": "Western Sahara", "YE": "Yemen", "ZM": "Zambia", "ZW": "Zimbabwe",
}

LABELS = {"line1": "Street address", "line2": "Apartment, suite or unit", "city": "City",
          "region": "Province, state or region", "postal": "Postal code"}


def _pairs(text):
    """'ON Ontario|QC Quebec' -> [("ON", "Ontario"), …]"""
    return [tuple(p.split(" ", 1)) for p in text.split("|")]


def _names(text):
    return [(n, n) for n in text.split("|")]


PROVINCES = _pairs("AB Alberta|BC British Columbia|MB Manitoba|NB New Brunswick|NL Newfoundland and Labrador|NS Nova Scotia|"
                   "NT Northwest Territories|NU Nunavut|ON Ontario|PE Prince Edward Island|QC Quebec|SK Saskatchewan|YT Yukon")
STATES = _pairs("AL Alabama|AK Alaska|AZ Arizona|AR Arkansas|CA California|CO Colorado|CT Connecticut|DE Delaware|"
                "DC District of Columbia|FL Florida|GA Georgia|HI Hawaii|ID Idaho|IL Illinois|IN Indiana|IA Iowa|KS Kansas|"
                "KY Kentucky|LA Louisiana|ME Maine|MD Maryland|MA Massachusetts|MI Michigan|MN Minnesota|MS Mississippi|"
                "MO Missouri|MT Montana|NE Nebraska|NV Nevada|NH New Hampshire|NJ New Jersey|NM New Mexico|NY New York|"
                "NC North Carolina|ND North Dakota|OH Ohio|OK Oklahoma|OR Oregon|PA Pennsylvania|RI Rhode Island|"
                "SC South Carolina|SD South Dakota|TN Tennessee|TX Texas|UT Utah|VT Vermont|VA Virginia|WA Washington|"
                "WV West Virginia|WI Wisconsin|WY Wyoming|AA Armed Forces Americas|AE Armed Forces Europe|AP Armed Forces Pacific")
AUSTRALIA = _pairs("ACT Australian Capital Territory|NSW New South Wales|NT Northern Territory|QLD Queensland|SA South Australia|"
                   "TAS Tasmania|VIC Victoria|WA Western Australia")
MEXICO = _names("Aguascalientes|Baja California|Baja California Sur|Campeche|Chiapas|Chihuahua|Ciudad de México|Coahuila|Colima|"
                "Durango|Estado de México|Guanajuato|Guerrero|Hidalgo|Jalisco|Michoacán|Morelos|Nayarit|Nuevo León|Oaxaca|"
                "Puebla|Querétaro|Quintana Roo|San Luis Potosí|Sinaloa|Sonora|Tabasco|Tamaulipas|Tlaxcala|Veracruz|Yucatán|Zacatecas")
BRAZIL = _pairs("AC Acre|AL Alagoas|AP Amapá|AM Amazonas|BA Bahia|CE Ceará|DF Distrito Federal|ES Espírito Santo|GO Goiás|"
                "MA Maranhão|MT Mato Grosso|MS Mato Grosso do Sul|MG Minas Gerais|PA Pará|PB Paraíba|PR Paraná|PE Pernambuco|"
                "PI Piauí|RJ Rio de Janeiro|RN Rio Grande do Norte|RS Rio Grande do Sul|RO Rondônia|RR Roraima|SC Santa Catarina|"
                "SP São Paulo|SE Sergipe|TO Tocantins")
INDIA = _names("Andaman and Nicobar Islands|Andhra Pradesh|Arunachal Pradesh|Assam|Bihar|Chandigarh|Chhattisgarh|"
               "Dadra and Nagar Haveli and Daman and Diu|Delhi|Goa|Gujarat|Haryana|Himachal Pradesh|Jammu and Kashmir|Jharkhand|"
               "Karnataka|Kerala|Ladakh|Lakshadweep|Madhya Pradesh|Maharashtra|Manipur|Meghalaya|Mizoram|Nagaland|Odisha|"
               "Puducherry|Punjab|Rajasthan|Sikkim|Tamil Nadu|Telangana|Tripura|Uttar Pradesh|Uttarakhand|West Bengal")
JAPAN = _names("Hokkaido|Aomori|Iwate|Miyagi|Akita|Yamagata|Fukushima|Ibaraki|Tochigi|Gunma|Saitama|Chiba|Tokyo|Kanagawa|Niigata|"
               "Toyama|Ishikawa|Fukui|Yamanashi|Nagano|Gifu|Shizuoka|Aichi|Mie|Shiga|Kyoto|Osaka|Hyogo|Nara|Wakayama|Tottori|"
               "Shimane|Okayama|Hiroshima|Yamaguchi|Tokushima|Kagawa|Ehime|Kochi|Fukuoka|Saga|Nagasaki|Kumamoto|Oita|Miyazaki|"
               "Kagoshima|Okinawa")
EMIRATES = _names("Abu Dhabi|Ajman|Dubai|Fujairah|Ras Al Khaimah|Sharjah|Umm Al Quwain")
HONG_KONG = _names("Hong Kong Island|Kowloon|New Territories")

# One country's format:
#   order   the fields it has, as they're filled in
#   labels  what differs from LABELS
#   regions [(saved value, name)] when there's a list to pick from
#   postal  (pattern, how its parts are joined, example): None when any text will do
#   lines   how it's written on an invoice
_STREET = ["{line1}", "{line2}"]
_DEFAULT = {"order": list(FIELDS), "lines": _STREET + ["{city}, {region} {postal}"]}


def _after(city="City", region=None, label="Postal code", regions=None, postal=None, line="{city}, {region} {postal}", extra=()):
    order = [f for f in FIELDS if f != "region" or region]
    labels = {"city": city, "postal": label, **({"region": region} if region else {})}
    return {"order": order, "labels": labels, "regions": regions, "postal": postal, "lines": _STREET + [line, *extra]}


def _before(postal=None, region=None, line="{postal} {city}", extra=(), label="Postal code", regions=None, line2=None):
    """The postal code comes before the city, as in most of Europe."""
    order = ["line1", "line2", "postal", "city"] + (["region"] if region else [])
    labels = {"postal": label, **({"region": region} if region else {}), **({"line2": line2} if line2 else {})}
    return {"order": order, "labels": labels, "regions": regions, "postal": postal, "lines": _STREET + [line, *extra]}


def _no_postal(region=None, regions=None, city="City"):
    order = ["line1", "line2", "city"] + (["region"] if region else [])
    return {"order": order, "labels": {"city": city, **({"region": region} if region else {})}, "regions": regions,
            "lines": _STREET + ["{city}"] + (["{region}"] if region else [])}


def _digits(n, example):
    return (rf"(\d{{{n}}})", "", example)


_D4, _D5, _D6 = (lambda e: _digits(4, e)), (lambda e: _digits(5, e)), (lambda e: _digits(6, e))
_ZIP = (r"(\d{5})(?:[- ]?(\d{4}))?", "-", "10001")
_THREE_TWO = lambda e: (r"(\d{3}) ?(\d{2})", " ", e)      # noqa: E731
_UK = (r"([A-Z]{1,2}\d[A-Z\d]?) ?(\d[A-Z]{2})", " ", "SW1A 1AA")

FORMATS = {
    "CA": _after(region="Province or territory", regions=PROVINCES,
                 postal=(r"([ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z])[ -]?(\d[ABCEGHJ-NPRSTV-Z]\d)", " ", "M5V 2T6")),
    "US": _after(region="State", regions=STATES, label="ZIP code", postal=_ZIP),
    "GB": _after(city="Town or city", label="Postcode", postal=_UK, line="{city}", extra=["{postal}"]),
    "IE": _after(city="Town or city", region="County", label="Eircode", postal=(r"([A-Z]\d[\dW]) ?([A-Z\d]{4})", " ", "D02 X285"),
                 line="{city}", extra=["{region}", "{postal}"]),
    "AU": _after(city="Suburb", region="State or territory", regions=AUSTRALIA, label="Postcode", postal=_D4("2000"),
                 line="{city} {region} {postal}"),
    "NZ": _after(label="Postcode", postal=_D4("6011"), line="{city} {postal}"),
    "ZA": _after(region="Province", postal=_D4("8001"), line="{city}", extra=["{region}", "{postal}"]),
    "PH": _after(region="Province", label="ZIP code", postal=_D4("1000")),
    "KR": _after(city="City or district", region="Province or metropolitan city", postal=_D5("03051")),
    "CN": _after(region="Province", postal=_D6("100000")),
    "TW": _after(city="City or county", region=None, postal=(r"(\d{3}(?:\d{2,3})?)", "", "100"), line="{city} {postal}"),
    "IN": _after(region="State", regions=INDIA, label="PIN code", postal=(r"(\d{3}) ?(\d{3})", "", "110001"),
                 line="{city} {postal}", extra=["{region}"]),
    "IL": _after(postal=(r"(\d{5}(?:\d{2})?)", "", "9614303"), line="{city} {postal}"),
    "UA": _after(region="Region", postal=_D5("01001"), line="{city}", extra=["{region}", "{postal}"]),
    "AR": _after(region="Province", postal=(r"([A-Z]?\d{4}(?:[A-Z]{3})?)", "", "C1425")),
    "CO": _after(region="Department", postal=_D6("110111"), line="{city}, {region}, {postal}"),
    "VN": _after(region="Province", postal=(r"(\d{5,6})", "", "100000")),
    "TH": _after(city="District", region="Province", postal=_D5("10110"), line="{city}", extra=["{region} {postal}"]),
    "ID": _after(region="Province", postal=_D5("10110")),
    "SG": {"order": ["line1", "line2", "postal"], "postal": _D6("049483"), "lines": _STREET + ["{postal}"]},
    "BR": {"order": ["postal", "line1", "line2", "city", "region"],
           "labels": {"postal": "CEP", "region": "State", "line2": "Neighbourhood, apartment"}, "regions": BRAZIL,
           "postal": (r"(\d{5})-?(\d{3})", "-", "01310-100"), "lines": _STREET + ["{city} - {region}", "{postal}"]},
    "JP": {"order": ["postal", "region", "city", "line1", "line2"], "labels": {"region": "Prefecture", "city": "City or ward"},
           "regions": JAPAN, "postal": (r"(\d{3})-?(\d{4})", "-", "100-0001"), "lines": _STREET + ["{city}, {region} {postal}"]},
    "MX": _before(_D5("06000"), region="State", regions=MEXICO, line2="Colonia, apartment", line="{postal} {city}, {region}"),
    "HK": _no_postal("Area", HONG_KONG, city="District"),
    "AE": _no_postal("Emirate", EMIRATES),
    "JM": _no_postal("Parish"), "BB": _no_postal("Parish"), "BS": _no_postal("Island"),
    "ES": _before(_D5("28013"), region="Province", extra=["{region}"]),
    "IT": _before(_D5("00184"), region="Province (2 letters)", line="{postal} {city} {region}"),
    "NL": _before((r"(\d{4}) ?([A-Z]{2})", " ", "1012 AB")),
    "PT": _before((r"(\d{4})-?(\d{3})", "-", "1100-148")),
    "PL": _before((r"(\d{2})-?(\d{3})", "-", "00-001")),
    "LT": _before((r"(?:LT-?)?(\d{5})", "", "01100")),
    "LV": _before((r"(?:LV-?)?(\d{4})", "", "1010")),
    "RO": _before(_D6("010011")),
    "IS": _before(_digits(3, "101")),
    **{c: _before(_THREE_TWO(e)) for c, e in (("SE", "111 22"), ("CZ", "110 00"), ("SK", "811 01"), ("GR", "105 57"))},
    **{c: _before(_D5(e)) for c, e in (("DE", "10115"), ("FR", "75001"), ("FI", "00100"), ("EE", "10111"), ("HR", "10000"),
                                       ("TR", "34000"), ("RS", "11000"), ("ME", "81000"), ("BA", "71000"), ("MC", "98000"),
                                       ("MA", "20000"), ("SM", "47890"))},
    **{c: _before(_D4(e)) for c, e in (("AT", "1010"), ("CH", "8001"), ("BE", "1000"), ("LU", "1009"), ("DK", "1050"),
                                       ("NO", "0150"), ("HU", "1011"), ("BG", "1000"), ("SI", "1000"), ("MK", "1000"),
                                       ("LI", "9490"), ("AL", "1001"), ("CY", "1010"), ("TN", "1000"))},
    **{c: _no_postal("Region or district") for c in ("AG", "AO", "BJ", "BW", "BZ", "CM", "DJ", "DM", "FJ", "GM", "GY", "KM", "MW",
                                                     "QA", "RW", "SC", "SL", "SR", "TG", "TO", "TV", "UG", "VU", "YE", "ZW")},
}


def format_of(country):
    f = FORMATS.get(country, _DEFAULT)
    return {"order": f["order"], "labels": {k: {**LABELS, **f.get("labels", {})}[k] for k in f["order"]},
            "regions": f.get("regions") or [], "example": f["postal"][2] if f.get("postal") else "", "lines": f["lines"]}


def formats_for_page():
    """What the form needs to adapt: every country that differs, and the rest under ''."""
    return {"": _page(_DEFAULT), **{c: _page(f) for c, f in FORMATS.items()}}


def _page(f):
    return {"order": f["order"], "labels": {k: {**LABELS, **f.get("labels", {})}[k] for k in f["order"]},
            "regions": f.get("regions") or [], "example": f["postal"][2] if f.get("postal") else "", "lines": f["lines"]}


def country_list():
    """[(code, name)], the common ones first."""
    return [(c, COUNTRIES[c]) for c in COMMON], [(c, n) for c, n in COUNTRIES.items() if c not in COMMON]


def blank(country=HOME):
    return {"country": country}


def is_blank(parts):
    return not any(parts.get(f) for f in FIELDS)


def clean(values):
    """(address, errors) from what was typed. Fields the country doesn't have are left out; a postal code gets its usual look."""
    country = values.get("country") or HOME
    if country not in COUNTRIES:
        return blank(), ["Country: pick one from the list."]
    f, out, errors = format_of(country), {"country": country}, []
    for k in [NAME] + f["order"]:
        v = re.sub(r"\s+", " ", str(values.get(k) or "")).strip()[:MOST]
        if v:
            out[k] = v
    if f["regions"] and out.get("region"):
        known = {v.lower(): v for v, _ in f["regions"]} | {n.lower(): v for v, n in f["regions"]}
        if out["region"].lower() in known:
            out["region"] = known[out["region"].lower()]
        else:
            errors.append(f"{f['labels']['region']}: pick one from the list.")
    rule = FORMATS.get(country, _DEFAULT).get("postal")
    if rule and out.get("postal"):
        m = re.fullmatch(rule[0], out["postal"].upper())
        if m:
            out["postal"] = rule[1].join(g for g in m.groups() if g)
        else:
            errors.append(f"Postal code: {out['postal']} doesn't look right for {COUNTRIES[country]}. It should look like {rule[2]}.")
    return out, errors


def compose(parts):
    """The address as it's written on an invoice. '' when only the country is known."""
    if is_blank(parts):
        return ""
    lines = [parts[NAME]] if parts.get(NAME) else []
    for line in format_of(parts.get("country"))["lines"]:
        text = re.sub(r"\{(\w+)\}", lambda m: parts.get(m[1], ""), line)
        text = re.sub(r"\s+", " ", re.sub(r"(,\s*)+", ", ", text)).strip(" ,-")
        if text:
            lines.append(text)
    if parts.get("country") and parts["country"] != HOME:
        lines.append(COUNTRIES[parts["country"]])
    return "\n".join(lines)


_CA = re.compile(r"^(.+?)[,\s]+([A-Z]{2})[,\s]+(" + FORMATS["CA"]["postal"][0].replace("(", "(?:") + r")$", re.I)
_US = re.compile(r"^(.+?)[,\s]+([A-Z]{2})[,\s]+(\d{5}(?:-\d{4})?)$")          # capitals: "de 75001" isn't Delaware


def parse(text):
    """A best guess at the fields of an address typed as one text. Nothing typed is lost: what isn't recognized stays in the
    street lines."""
    lines = [ln for ln in (re.sub(r"\s+", " ", p).strip(" ,") for p in (text or "").splitlines()) if ln]
    if not lines:
        return blank()
    if len(lines) == 1:
        parts = [p.strip() for p in lines[0].split(",") if p.strip()]
        if len(parts) >= 3:                       # "1 King St W, Toronto, ON M5H 1A1"
            lines = [", ".join(parts[:-2]), ", ".join(parts[-2:])]
    names = {n.lower(): c for c, n in COUNTRIES.items()} | {"usa": "US", "u.s.a.": "US", "united states of america": "US", "uk": "GB"}
    country = names.get(lines[-1].lower()) if len(lines) > 1 else None
    body = lines[:-1] if country else lines
    out = {"country": country or HOME}
    for code, pattern, regions in (("CA", _CA, PROVINCES), ("US", _US, STATES)):
        m = pattern.match(body[-1])
        if m and m[2].upper() in dict(regions) and (country or code) == code and len(body) > 1:
            got, errors = clean({"country": code, "city": m[1], "region": m[2].upper(), "postal": m[3]})
            if not errors:
                out, body = got, body[:-1]
                break
    if body:
        out["line1"] = body[0]
    if len(body) > 1:
        out["line2"] = ", ".join(body[1:])
    return out


def dump(parts):
    return None if is_blank(parts) else json.dumps({k: parts[k] for k in ("country", NAME, *FIELDS) if parts.get(k)}, ensure_ascii=False)


def load(saved, text):
    """The fields of a saved address: its own when they say the same as its text (which is what's printed), otherwise a best
    guess from the text. They differ when an older version of the app changed the text."""
    try:
        parts = json.loads(saved) if saved else None
    except ValueError:
        parts = None
    if isinstance(parts, dict) and parts.get("country") in COUNTRIES and _words(compose(parts)) == _words(text):
        return parts
    return parse(text)


def _words(text):
    return sorted(re.findall(r"\w+", (text or "").lower()))
