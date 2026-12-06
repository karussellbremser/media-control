"""Which small flag stands before the name of a country or a language in the web UI, and what a country is called there. The files are web/static/flags/<code>.svg:
the set of flag-icons (see LICENSE.flag-icons.txt there), plus su (the Soviet Union, from Wikimedia Commons, public domain)
and an (the Netherlands Antilles of 1959-1986), silent (no linguistic content) and multiple (several languages), which were
drawn for this project."""
import os

_FLAG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "flags")
_AVAILABLE = frozenset(name[:-4] for name in os.listdir(_FLAG_DIR) if name.endswith(".svg"))

# a country whose flag has another code: Czechoslovakia's is the one the Czech Republic kept
_COUNTRY_ALIASES = {"cs": "cz"}

_SILENT = "zxx" # ISO 639-3 for "no linguistic content"
_MULTIPLE = "mul" # ISO 639-3 for "multiple languages"

# A language has no flag of its own: it gets that of the country it is from, by its ISO 639-3 code. Left out on purpose, i.e.
# shown without a flag: unknown languages, sign languages (not to be mistaken for the spoken one), historic languages,
# and those no one country's flag would stand for (Yiddish, Romany, Native American languages, ...). English: see languageFlag
_LANGUAGE_FLAGS = {
    _SILENT: "silent",
    _MULTIPLE: "multiple",
    "afr": "za", "amh": "et", "ara": "sa", "aze": "az", "bel": "by", "ben": "bd", "bos": "ba", "bul": "bg", "cat": "es-ct",
    "ces": "cz", "cmn": "cn", "cym": "gb-wls", "dan": "dk", "deu": "de", "ell": "gr", "est": "ee", "eus": "es-pv", "fas": "ir",
    "fil": "ph", "fin": "fi", "fra": "fr", "gla": "gb-sct", "gle": "ie", "glg": "es-ga", "gsw": "ch", "guj": "in", "heb": "il",
    "hin": "in", "hrv": "hr", "hun": "hu", "hye": "am", "ind": "id", "isl": "is", "ita": "it", "jpn": "jp", "kal": "gl",
    "kan": "in", "kat": "ge", "kaz": "kz", "khm": "kh", "kor": "kr", "lao": "la", "lav": "lv", "lit": "lt", "ltz": "lu",
    "mal": "in", "mar": "in", "mkd": "mk", "mlt": "mt", "mon": "mn", "msa": "my", "mya": "mm", "nep": "np", "nld": "nl",
    "nno": "no", "nob": "no", "nor": "no", "pan": "in", "pol": "pl", "por": "pt", "ron": "ro", "rus": "ru", "sin": "lk",
    "slk": "sk", "slv": "si", "spa": "es", "sqi": "al", "srp": "rs", "swa": "tz", "swe": "se", "tam": "in", "tel": "in",
    "tgl": "ph", "tha": "th", "tur": "tr", "ukr": "ua", "urd": "pk", "uzb": "uz", "vie": "vn", "wuu": "cn", "yue": "hk",
    "zho": "cn", "zul": "za",
}

# The name a country goes by in the web UI where ISO 3166's official one is not what anyone says ("Korea, Republic of"), by
# that official name as iso_country_enum has it (not by code: CS was Czechoslovakia and later Serbia and Montenegro). Those of
# iso-codes' common_name entries, plus the like. Every other country keeps its ISO name.
_COUNTRY_NAMES = {
    "Bolivia, Plurinational State of": "Bolivia",
    "Brunei Darussalam": "Brunei",
    "Burma, Socialist Republic of the Union of": "Burma",
    "Congo, The Democratic Republic of the": "Democratic Republic of the Congo",
    "Czechoslovakia, Czechoslovak Socialist Republic": "Czechoslovakia",
    "Holy See (Vatican City State)": "Vatican City",
    "Iran, Islamic Republic of": "Iran",
    "Korea, Democratic People's Republic of": "North Korea",
    "Korea, Republic of": "South Korea",
    "Lao People's Democratic Republic": "Laos",
    "Micronesia, Federated States of": "Micronesia",
    "Moldova, Republic of": "Moldova",
    "Palestine, State of": "Palestine",
    "Russian Federation": "Russia",
    "Syrian Arab Republic": "Syria",
    "Taiwan, Province of China": "Taiwan",
    "Tanzania, United Republic of": "Tanzania",
    "Upper Volta, Republic of": "Upper Volta",
    "USSR, Union of Soviet Socialist Republics": "Soviet Union",
    "Venezuela, Bolivarian Republic of": "Venezuela",
    "Viet Nam": "Vietnam",
    "Virgin Islands, British": "British Virgin Islands",
    "Virgin Islands, U.S.": "U.S. Virgin Islands",
    "Yugoslavia, (Socialist) Federal Republic of": "Yugoslavia",
    "Zaire, Republic of": "Zaire",
}

def countryName(isoName):
    """The name a country goes by in the web UI, given ISO 3166's: the common one where the official one reads oddly."""
    return _COUNTRY_NAMES.get(isoName, isoName)

def countryFlag(alpha2):
    """The flag code of a country (ISO 3166-1 alpha-2), or None when there is no file for it."""
    code = (alpha2 or "").lower()
    code = _COUNTRY_ALIASES.get(code, code)
    return code if code in _AVAILABLE else None

def languageFlag(iso639_3, countries=()):
    """The flag code of a language, or None. countries: the alpha-2 codes of the production countries of the title the
    language is named for -- English gets the flag of the UK if the UK is among them and the USA is not, else that of the USA."""
    if iso639_3 == "eng":
        return "gb" if "GB" in countries and "US" not in countries else "us"
    code = _LANGUAGE_FLAGS.get(iso639_3)
    return code if code in _AVAILABLE else None

def languageName(iso639_3, name):
    """The name a language goes by in the web UI: ISO's, except that "no linguistic content" is just "Silent"."""
    return "Silent" if iso639_3 == _SILENT else name
