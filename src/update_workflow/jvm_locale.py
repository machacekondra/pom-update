"""Translate a restricted locale identifier into JVM test options."""

import re

_LOCALE = re.compile(r"([A-Za-z]{2,3})-([A-Za-z]{2})")


def normalize_locale(value: str) -> str:
    match = _LOCALE.fullmatch(value.strip())
    if match is None:
        raise ValueError("Expected a JVM test locale in language-country form, such as en-GB")
    language, country = match.groups()
    return f"{language.lower()}-{country.upper()}"


def jvm_locale_options(locale: str) -> str:
    language, country = normalize_locale(locale).split("-")
    return f"-Duser.language={language} -Duser.country={country}"
