"""Read restricted locale requests from test repair responses."""

from __future__ import annotations

import shlex
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError

from ..jvm_locale import normalize_locale
from ._pom_xml import child, children, element_ranges

_LANGUAGE = "-Duser.language"
_COUNTRY = "-Duser.country"
_FLAGS = {_LANGUAGE, _COUNTRY}


def locale_response(response: str) -> tuple[str, str | None]:
    """Consume a TEST_LOCALE directive on the first nonblank line."""
    first, _, remaining = response.lstrip().partition("\n")
    if first.startswith("TEST_LOCALE="):
        return remaining, normalize_locale(first.removeprefix("TEST_LOCALE="))
    return response, None


def _text(node: minidom.Element | None) -> str:
    if node is None:
        return ""
    return "".join(part.data for part in node.childNodes
                   if part.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE))


def _surefire_configs(document: minidom.Document) -> list[minidom.Element | None]:
    project = document.documentElement
    configs = []
    for scope in [project, *children(child(project, "profiles"), "profile")]:
        build = child(scope, "build")
        for container in (build, child(build, "pluginManagement")):
            for plugin in children(child(container, "plugins"), "plugin"):
                if (_text(child(plugin, "artifactId")).strip() == "maven-surefire-plugin"
                        and _text(child(plugin, "groupId")).strip() in ("", "org.apache.maven.plugins")):
                    configs.append(child(plugin, "configuration"))
    return configs


def _added_locale(before: str, after: str) -> str | None:
    """Accept just the two literal locale options added to the original arguments."""
    try:
        original = shlex.split(before)
        updated = shlex.split(after)
    except ValueError:
        return None
    if any(option.partition("=")[0] in _FLAGS for option in original):
        # Existing Surefire arguments take precedence over JAVA_TOOL_OPTIONS.
        return None
    values: dict[str, str] = {}
    remaining = []
    for option in updated:
        flag, equals, value = option.partition("=")
        if flag in _FLAGS:
            if not equals or flag in values:
                return None
            values[flag] = value
        else:
            remaining.append(option)
    if remaining != original or values.keys() != _FLAGS:
        return None
    try:
        return normalize_locale(f"{values[_LANGUAGE]}-{values[_COUNTRY]}")
    except ValueError:
        return None


def _whole_line(source: bytes, begin: int, end: int) -> tuple[int, int]:
    """Remove the indentation and newline too when the element owns its line."""
    first = source.rfind(b"\n", 0, begin) + 1
    last = source.find(b"\n", end)
    if last >= 0 and not source[first:begin].strip() and not source[end:last].strip():
        return first, last + 1
    return begin, end


def translate_surefire_locale(before: str, after: str) -> tuple[str, str | None]:
    """Move new Surefire locale flags out of a POM candidate into a locale request.

    The caller still validates the remaining POM changes before running Maven.
    """
    try:
        old, new = minidom.parseString(before), minidom.parseString(after)
    except ExpatError:
        return after, None
    old_configs, new_configs = _surefire_configs(old), _surefire_configs(new)
    if old.doctype or new.doctype or len(old_configs) != len(new_configs):
        return after, None

    original, candidate = before.encode("utf-8"), after.encode("utf-8")
    replacements: list[tuple[minidom.Element, minidom.Element | None]] = []
    locale = None
    for old_config, new_config in zip(old_configs, new_configs):
        old_args, new_args = child(old_config, "argLine"), child(new_config, "argLine")
        if new_args is None or new_args.hasAttributes() or any(
            node.nodeType != Node.TEXT_NODE for node in new_args.childNodes
        ):
            continue
        requested = _added_locale(_text(old_args), _text(new_args))
        if requested is None:
            continue
        if locale is not None and requested != locale:
            raise ValueError("The model proposed conflicting Surefire test locales")
        locale = requested
        # The model can add a configuration containing just argLine to an
        # existing plugin. Remove the now-unneeded wrapper in that case.
        if old_config is None and new_config is not None and not new_config.hasAttributes() and all(
            node is new_args or (node.nodeType == Node.TEXT_NODE and not node.data.strip())
            for node in new_config.childNodes
        ):
            replacements.append((new_config, None))
        else:
            replacements.append((new_args, old_args))

    if not replacements:
        return after, None
    old_ranges, new_ranges = element_ranges(original, old), element_ranges(candidate, new)
    for element, restore in sorted(replacements, key=lambda item: new_ranges[item[0]][0], reverse=True):
        begin, end = new_ranges[element]
        if restore is None:
            begin, end = _whole_line(candidate, begin, end)
            replacement = b""
        else:
            start, stop = old_ranges[restore]
            replacement = original[start:stop]
        candidate = candidate[:begin] + replacement + candidate[end:]
    return candidate.decode("utf-8"), locale
