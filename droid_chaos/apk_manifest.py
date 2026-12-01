"""Pure-Python APK ZIP + AndroidManifest.xml (binary AXML & text XML) inspector."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import struct
from typing import Any
import xml.etree.ElementTree as ET
import zipfile
import zlib

from .errors import DroidChaosError, reject
from .scenario import validate_package_name

ANDROID_NS = "http://schemas.android.com/apk/res/android"
_ANDROID_PREFIX = f"{{{ANDROID_NS}}}"

MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MiB uncompressed AndroidManifest.xml
MAX_APK_BYTES = 512 * 1024 * 1024  # Bound hashing and ZIP central-directory input.
MAX_ZIP_ENTRIES = 100_000
MAX_ZIP_ENTRY_BYTES = 512 * 1024 * 1024  # 512 MiB sanity ceiling per ZIP entry
_HASH_CHUNK_BYTES = 65_536

_RES_XML_TYPE = 0x0003
_RES_STRING_POOL_TYPE = 0x0001
_RES_XML_START_NAMESPACE_TYPE = 0x0100
_RES_XML_END_NAMESPACE_TYPE = 0x0101
_RES_XML_START_ELEMENT_TYPE = 0x0102
_RES_XML_END_ELEMENT_TYPE = 0x0103
_RES_XML_CDATA_TYPE = 0x0104
_RES_XML_RESOURCE_MAP_TYPE = 0x0180
_UTF8_FLAG = 0x0100

_TYPE_REFERENCE = 0x01
_TYPE_STRING = 0x03
_TYPE_INT_DEC = 0x10
_TYPE_INT_HEX = 0x11
_TYPE_INT_BOOLEAN = 0x12

_ANDROID_ATTR_RES_IDS: dict[int, str] = {
    0x01010003: "name",
    0x01010006: "permission",
    0x01010010: "exported",
    0x0101001E: "enabled",
    0x01010025: "targetActivity",
    0x0101020C: "minSdkVersion",
    0x0101021B: "versionCode",
    0x0101021C: "versionName",
    0x01010270: "targetSdkVersion",
}

_MAIN_ACTION = "android.intent.action.MAIN"
_LAUNCHER_CATEGORY = "android.intent.category.LAUNCHER"
_LEANBACK_CATEGORY = "android.intent.category.LEANBACK_LAUNCHER"

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class IntentFilterSpec:
    """Single <intent-filter> declaration."""

    actions: tuple[str, ...]
    categories: tuple[str, ...]


@dataclass(frozen=True)
class ApkComponent:
    """Parsed Android application component (<activity>, <activity-alias>, <service>, <receiver>)."""

    name: str
    kind: str
    exported: bool | None
    enabled: bool | None
    permission: str | None
    intent_filters: tuple[IntentFilterSpec, ...]
    target_activity: str | None = None

    @property
    def is_exported(self) -> bool:
        if self.exported is not None:
            return self.exported
        return bool(self.intent_filters)

    @property
    def actions(self) -> tuple[str, ...]:
        seen: list[str] = []
        for flt in self.intent_filters:
            for act in flt.actions:
                if act not in seen:
                    seen.append(act)
        return tuple(seen)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "exported": self.is_exported,
            "explicit_exported": self.exported,
            "enabled": True if self.enabled is None else self.enabled,
            "permission": self.permission,
            "actions": list(self.actions),
        }


@dataclass(frozen=True)
class ApkManifest:
    """Structured metadata extracted from an APK's AndroidManifest.xml."""

    apk_path: str
    apk_sha256: str
    manifest_format: str
    package: str
    version_code: int | None
    version_name: str | None
    min_sdk: int | None
    target_sdk: int | None
    launcher_activity: str | None
    launcher_resolution: str | None
    exported_activities: tuple[str, ...]
    exported_services: tuple[str, ...]
    exported_receivers: tuple[str, ...]
    permissions: tuple[str, ...]
    activities: tuple[ApkComponent, ...]
    services: tuple[ApkComponent, ...]
    receivers: tuple[ApkComponent, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "apk_path": self.apk_path,
            "apk_sha256": self.apk_sha256,
            "manifest_format": self.manifest_format,
            "package": self.package,
            "version_code": self.version_code,
            "version_name": self.version_name,
            "min_sdk": self.min_sdk,
            "target_sdk": self.target_sdk,
            "launcher_activity": self.launcher_activity,
            "launcher_resolution": self.launcher_resolution,
            "exported_activities": list(self.exported_activities),
            "exported_services": list(self.exported_services),
            "exported_receivers": list(self.exported_receivers),
            "permissions": list(self.permissions),
            "activities": [item.to_dict() for item in self.activities],
            "services": [item.to_dict() for item in self.services],
            "receivers": [item.to_dict() for item in self.receivers],
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _validate_zip_entry_name(name: str, location: str) -> None:
    if not name or "\0" in name:
        reject("E_SCHEMA", f"Unsafe ZIP entry name {name!r}", location)
    if name.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(name):
        reject("E_SCHEMA", f"ZIP entry uses absolute or drive path (zip-slip): {name!r}", location)
    parts = re.split(r"[/\\]+", name)
    if ".." in parts:
        reject("E_SCHEMA", f"ZIP entry uses parent traversal (zip-slip): {name!r}", location)


def _read_apk_manifest_bytes(apk_path: str | Path) -> tuple[Path, str, bytes]:
    raw_path = str(apk_path)
    if not raw_path or not raw_path.strip() or "\0" in raw_path:
        reject("E_IO", "Invalid APK path", raw_path)
    try:
        resolved = Path(raw_path).resolve()
    except (OSError, RuntimeError) as exc:
        raise DroidChaosError("E_IO", str(exc), raw_path) from exc
    if not resolved.is_file():
        reject("E_IO", f"APK file not found: {resolved}", str(resolved))

    loc = str(resolved)
    try:
        if resolved.stat().st_size > MAX_APK_BYTES:
            reject("E_LIMIT", f"APK exceeds {MAX_APK_BYTES} bytes", loc)
        apk_sha256 = _sha256_file(resolved)
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), loc) from exc

    try:
        with zipfile.ZipFile(resolved, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                reject("E_LIMIT", f"APK ZIP entry count exceeds {MAX_ZIP_ENTRIES}", loc)

            manifest_info: zipfile.ZipInfo | None = None
            for info in infos:
                _validate_zip_entry_name(info.filename, loc)
                if info.file_size < 0 or info.file_size > MAX_ZIP_ENTRY_BYTES:
                    reject(
                        "E_LIMIT",
                        f"APK ZIP entry {info.filename!r} size {info.file_size} exceeds safe bounds",
                        loc,
                    )
                if info.filename == "AndroidManifest.xml":
                    if info.is_dir():
                        reject("E_SCHEMA", "AndroidManifest.xml entry must not be a directory", loc)
                    if manifest_info is not None:
                        reject("E_SCHEMA", "APK contains duplicate AndroidManifest.xml entries", loc)
                    manifest_info = info

            if manifest_info is None:
                reject("E_SCHEMA", "APK archive is missing AndroidManifest.xml", loc)

            assert manifest_info is not None
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                reject(
                    "E_LIMIT",
                    f"AndroidManifest.xml exceeds {MAX_MANIFEST_BYTES} bytes",
                    loc,
                )

            with zf.open(manifest_info, "r") as handle:
                data = handle.read(MAX_MANIFEST_BYTES + 1)
    except DroidChaosError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError, NotImplementedError) as exc:
        raise DroidChaosError("E_IO", f"Corrupt or unreadable APK archive: {exc}", loc) from exc

    if len(data) > MAX_MANIFEST_BYTES:
        reject("E_LIMIT", f"AndroidManifest.xml exceeds {MAX_MANIFEST_BYTES} bytes", loc)
    if not data:
        reject("E_SCHEMA", "AndroidManifest.xml is empty", loc)
    return resolved, apk_sha256, data


def _parse_int_or_none(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > 64:
        reject("E_SCHEMA", "Manifest numeric attribute exceeds supported bounds")
    if re.fullmatch(r"[+-]?\d+", stripped):
        return int(stripped, 10)
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", stripped):
        return int(stripped, 16)
    return None


def _parse_bool_or_none(value: str | None) -> bool | None:
    if value is None:
        return None
    low = value.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    reject("E_SCHEMA", f"Unresolved or unsupported manifest boolean: {value!r}")


def _check_version_major(value: str | None, location: str) -> None:
    if value is not None and _parse_int_or_none(value) != 0:
        reject("E_SCHEMA", "Nonzero or unresolved versionCodeMajor is unsupported; long-version downgrade ordering is not inferred", location)


def _resolve_component_name(raw_name: str | None, package: str | None) -> str | None:
    if raw_name is None:
        return None
    name = raw_name.strip()
    if not name:
        return None
    if name.startswith(".") and package:
        return f"{package}{name}"
    if "." not in name and package:
        return f"{package}.{name}"
    return name


def _get_xml_attr(elem: ET.Element, name: str) -> str | None:
    for key in (f"{_ANDROID_PREFIX}{name}", f"android:{name}", name):
        value = elem.attrib.get(key)
        if value is not None:
            return value
    return None


def _parse_text_xml(text: str, location: str) -> dict[str, Any]:
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        reject("E_SCHEMA", "XML DOCTYPE/ENTITY declarations are not permitted in AndroidManifest.xml", location)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise DroidChaosError("E_SCHEMA", f"Malformed AndroidManifest.xml: {exc}", location) from exc

    if root.tag.split("}")[-1] != "manifest":
        reject("E_SCHEMA", f"Expected <manifest> root element, got <{root.tag}>", location)

    raw_pkg = root.attrib.get("package") or _get_xml_attr(root, "package")
    if not isinstance(raw_pkg, str) or not raw_pkg.strip():
        reject("E_SCHEMA", "AndroidManifest.xml is missing <manifest package=...>", location)
    package = validate_package_name(raw_pkg.strip(), f"{location}:manifest.package")

    version_code = _parse_int_or_none(_get_xml_attr(root, "versionCode"))
    _check_version_major(_get_xml_attr(root, "versionCodeMajor"), location)
    raw_vname = _get_xml_attr(root, "versionName")
    version_name = raw_vname.strip() if isinstance(raw_vname, str) and raw_vname.strip() else None

    min_sdk: int | None = None
    target_sdk: int | None = None
    uses_sdk = root.find("uses-sdk")
    if uses_sdk is not None:
        min_sdk = _parse_int_or_none(_get_xml_attr(uses_sdk, "minSdkVersion"))
        target_sdk = _parse_int_or_none(_get_xml_attr(uses_sdk, "targetSdkVersion"))

    permissions: list[str] = []
    for tag_name in ("uses-permission", "uses-permission-sdk-23"):
        for elem in root.findall(tag_name):
            perm = _get_xml_attr(elem, "name")
            if perm:
                perm = perm.strip()
                if perm and perm not in permissions:
                    permissions.append(perm)

    activities: list[ApkComponent] = []
    services: list[ApkComponent] = []
    receivers: list[ApkComponent] = []

    app = root.find("application")
    if app is not None:
        app_enabled = _parse_bool_or_none(_get_xml_attr(app, "enabled"))
        app_permission = _get_xml_attr(app, "permission")
        for child in app:
            tag = child.tag.split("}")[-1]
            if tag not in ("activity", "activity-alias", "service", "receiver"):
                continue
            comp_name = _resolve_component_name(_get_xml_attr(child, "name"), package)
            if not comp_name:
                continue
            filters: list[IntentFilterSpec] = []
            for intent in child.findall("intent-filter"):
                actions: list[str] = []
                categories: list[str] = []
                for action in intent.findall("action"):
                    act_name = _get_xml_attr(action, "name")
                    if act_name and act_name.strip() and act_name.strip() not in actions:
                        actions.append(act_name.strip())
                for cat in intent.findall("category"):
                    cat_name = _get_xml_attr(cat, "name")
                    if cat_name and cat_name.strip() and cat_name.strip() not in categories:
                        categories.append(cat_name.strip())
                filters.append(IntentFilterSpec(actions=tuple(actions), categories=tuple(categories)))

            raw_perm = _get_xml_attr(child, "permission")
            if raw_perm is None:
                raw_perm = app_permission
            raw_target = _get_xml_attr(child, "targetActivity") if tag == "activity-alias" else None
            comp = ApkComponent(
                name=comp_name,
                kind=tag,
                exported=_parse_bool_or_none(_get_xml_attr(child, "exported")),
                enabled=False if app_enabled is False else _parse_bool_or_none(_get_xml_attr(child, "enabled")),
                permission=raw_perm.strip() if isinstance(raw_perm, str) and raw_perm.strip() else None,
                intent_filters=tuple(filters),
                target_activity=_resolve_component_name(raw_target, package),
            )
            if tag in ("activity", "activity-alias"):
                activities.append(comp)
            elif tag == "service":
                services.append(comp)
            else:
                receivers.append(comp)

    return {
        "format": "xml",
        "package": package,
        "version_code": version_code,
        "version_name": version_name,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "permissions": tuple(permissions),
        "activities": tuple(activities),
        "services": tuple(services),
        "receivers": tuple(receivers),
    }


def _read_utf8_len(data: bytes, pos: int, limit: int, location: str) -> tuple[int, int]:
    if pos >= limit:
        reject("E_SCHEMA", "Truncated UTF-8 string length in AXML string pool", location)
    first = data[pos]
    pos += 1
    if first & 0x80:
        if pos >= limit:
            reject("E_SCHEMA", "Truncated 2-byte UTF-8 string length in AXML string pool", location)
        second = data[pos]
        pos += 1
        return ((first & 0x7F) << 8) | second, pos
    return first, pos


def _read_utf16_len(data: bytes, pos: int, limit: int, location: str) -> tuple[int, int]:
    if pos + 2 > limit:
        reject("E_SCHEMA", "Truncated UTF-16 string length in AXML string pool", location)
    first = struct.unpack_from("<H", data, pos)[0]
    pos += 2
    if first & 0x8000:
        if pos + 2 > limit:
            reject("E_SCHEMA", "Truncated 2-word UTF-16 string length in AXML string pool", location)
        second = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        return ((first & 0x7FFF) << 16) | second, pos
    return first, pos


def _decode_string_pool(data: bytes, pool_offset: int, limit: int, location: str) -> tuple[list[str], int]:
    if pool_offset + 28 > limit:
        reject("E_SCHEMA", "Truncated AXML string pool header", location)
    chunk_type, header_size, chunk_size = struct.unpack_from("<HHI", data, pool_offset)
    if chunk_type != _RES_STRING_POOL_TYPE:
        reject("E_SCHEMA", f"Expected AXML string pool chunk 0x0001, got 0x{chunk_type:04x}", location)
    if header_size < 28 or chunk_size < header_size or pool_offset + chunk_size > limit:
        reject("E_SCHEMA", "Invalid or truncated AXML string pool chunk bounds", location)
    chunk_end = pool_offset + chunk_size

    string_count, _style_count, flags, strings_start, _styles_start = struct.unpack_from(
        "<IIIII", data, pool_offset + 8
    )
    offsets_base = pool_offset + header_size
    if offsets_base + string_count * 4 > chunk_end:
        reject("E_SCHEMA", "AXML string offset table exceeds chunk bounds", location)
    if strings_start < header_size + (string_count + _style_count) * 4 or pool_offset + strings_start > chunk_end:
        if string_count > 0:
            reject("E_SCHEMA", "AXML string data start offset exceeds chunk bounds", location)

    is_utf8 = bool(flags & _UTF8_FLAG)
    strings_base = pool_offset + strings_start
    strings: list[str] = []
    for index in range(string_count):
        rel = struct.unpack_from("<I", data, offsets_base + index * 4)[0]
        pos = strings_base + rel
        if pos < strings_base or pos >= chunk_end:
            reject("E_SCHEMA", f"AXML string offset {index} out of bounds", location)
        if is_utf8:
            _char_len, pos = _read_utf8_len(data, pos, chunk_end, location)
            byte_len, pos = _read_utf8_len(data, pos, chunk_end, location)
            end = pos + byte_len
            if end >= chunk_end or data[end] != 0:
                reject("E_SCHEMA", f"AXML UTF-8 string {index} exceeds chunk bounds", location)
            try:
                decoded = data[pos:end].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DroidChaosError("E_SCHEMA", "Invalid AXML UTF-8 string", location) from exc
            if len(decoded.encode("utf-16-le")) // 2 != _char_len:
                reject("E_SCHEMA", "AXML UTF-8 string character count mismatch", location)
            strings.append(decoded)
        else:
            char_len, pos = _read_utf16_len(data, pos, chunk_end, location)
            end = pos + char_len * 2
            if end + 2 > chunk_end or data[end:end + 2] != b"\x00\x00":
                reject("E_SCHEMA", f"AXML UTF-16 string {index} exceeds chunk bounds", location)
            try:
                strings.append(data[pos:end].decode("utf-16-le"))
            except UnicodeDecodeError as exc:
                raise DroidChaosError("E_SCHEMA", "Invalid AXML UTF-16 string", location) from exc
    return strings, chunk_end


def _axml_string(strings: list[str], idx: int) -> str | None:
    if idx == 0xFFFFFFFF or idx < 0 or idx >= len(strings):
        return None
    return strings[idx]


def _parse_axml(data: bytes, location: str) -> dict[str, Any]:
    if len(data) < 8:
        reject("E_SCHEMA", "Truncated binary AXML header", location)
    chunk_type, header_size, file_size = struct.unpack_from("<HHI", data, 0)
    if chunk_type != _RES_XML_TYPE:
        reject("E_SCHEMA", f"Expected binary AXML root chunk 0x0003, got 0x{chunk_type:04x}", location)
    if header_size != 8 or file_size < header_size or file_size != len(data):
        reject("E_SCHEMA", "Invalid binary AXML header or file size", location)

    limit = file_size
    strings, cursor = _decode_string_pool(data, header_size, limit, location)
    resource_map: list[int] = []

    stack: list[str] = []
    manifest_seen = False
    raw_package: str | None = None
    version_code: int | None = None
    version_name: str | None = None
    min_sdk: int | None = None
    target_sdk: int | None = None
    permissions: list[str] = []
    raw_components: list[dict[str, Any]] = []
    current_comp: dict[str, Any] | None = None
    current_filter: dict[str, list[str]] | None = None
    app_enabled: bool | None = None
    app_permission: str | None = None

    while cursor < limit:
        if cursor + 8 > limit:
            reject("E_SCHEMA", "Truncated binary AXML chunk header", location)
        c_type, c_header, c_size = struct.unpack_from("<HHI", data, cursor)
        if c_size < 8 or c_header < 8 or c_header > c_size or cursor + c_size > limit:
            reject("E_SCHEMA", "Corrupt or truncated binary AXML chunk", location)

        if c_type == _RES_XML_RESOURCE_MAP_TYPE:
            payload_len = c_size - c_header
            if payload_len % 4:
                reject("E_SCHEMA", "Invalid AXML resource map size", location)
            count = payload_len // 4
            resource_map = list(struct.unpack_from(f"<{count}I", data, cursor + c_header))
        elif c_type == _RES_XML_START_ELEMENT_TYPE:
            if c_header != 16 or cursor + 36 > cursor + c_size:
                reject("E_SCHEMA", "Truncated AXML START_ELEMENT chunk", location)
            name_idx = struct.unpack_from("<I", data, cursor + 20)[0]
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, cursor + 24)
            elem_raw = _axml_string(strings, name_idx)
            if not elem_raw:
                reject("E_SCHEMA", "AXML START_ELEMENT references invalid element name", location)
            assert elem_raw is not None
            elem_name = elem_raw.split(":")[-1]

            if attr_start < 20 or (attr_count > 0 and attr_size < 20):
                reject("E_SCHEMA", "Invalid AXML attribute stride", location)
            attr_base = cursor + c_header + attr_start
            if attr_count > 0 and attr_base + attr_count * attr_size > cursor + c_size:
                reject("E_SCHEMA", "AXML attributes exceed element chunk bounds", location)

            attrs: dict[str, str] = {}
            for idx in range(attr_count):
                apos = attr_base + idx * attr_size
                ns_idx, a_name_idx, raw_val_idx, _t_size, _res0, data_type, data_val = struct.unpack_from(
                    "<IIIHBBi", data, apos
                )
                ns_uri = _axml_string(strings, ns_idx)
                if ns_idx != 0xFFFFFFFF and ns_uri is None:
                    reject("E_SCHEMA", "Invalid AXML attribute namespace index", location)
                if _t_size != 8 or _res0 != 0:
                    reject("E_SCHEMA", "Invalid AXML typed attribute header", location)
                if ns_uri is not None and ns_uri != "" and ns_uri != ANDROID_NS:
                    continue
                a_name = _axml_string(strings, a_name_idx)
                if not a_name and a_name_idx < len(resource_map):
                    a_name = _ANDROID_ATTR_RES_IDS.get(resource_map[a_name_idx])
                if not a_name:
                    reject("E_SCHEMA", "Invalid AXML attribute name index or unresolved name", location)
                a_name = a_name.split(":")[-1]
                if a_name in attrs:
                    reject("E_SCHEMA", f"Duplicate AXML attribute {a_name!r}", location)

                raw_val = _axml_string(strings, raw_val_idx)
                if raw_val_idx != 0xFFFFFFFF and raw_val is None:
                    reject("E_SCHEMA", "Invalid AXML raw value index", location)
                if raw_val is not None:
                    attrs[a_name] = raw_val
                elif data_type == _TYPE_STRING:
                    str_val = _axml_string(strings, data_val & 0xFFFFFFFF)
                    if str_val is not None:
                        attrs[a_name] = str_val
                    else:
                        reject("E_SCHEMA", "Invalid AXML typed string index", location)
                elif data_type in (_TYPE_INT_DEC, _TYPE_INT_HEX):
                    attrs[a_name] = str(data_val)
                elif data_type == _TYPE_INT_BOOLEAN:
                    attrs[a_name] = "true" if data_val != 0 else "false"
                elif data_type == _TYPE_REFERENCE:
                    attrs[a_name] = f"@0x{data_val & 0xFFFFFFFF:08x}"
                else:
                    attrs[a_name] = f"unsupported-type-0x{data_type:02x}"

            parent = stack[-1] if stack else None
            if parent is None and (manifest_seen or elem_name != "manifest"):
                reject("E_SCHEMA", "AXML must contain exactly one manifest root", location)
            stack.append(elem_name)

            if parent is None and elem_name == "manifest":
                manifest_seen = True
                _check_version_major(attrs.get("versionCodeMajor"), location)
                if "package" in attrs and attrs["package"].strip():
                    raw_package = attrs["package"].strip()
                if "versionCode" in attrs:
                    version_code = _parse_int_or_none(attrs["versionCode"])
                if "versionName" in attrs and attrs["versionName"].strip():
                    version_name = attrs["versionName"].strip()
            elif parent == "manifest" and elem_name == "uses-sdk":
                if "minSdkVersion" in attrs:
                    min_sdk = _parse_int_or_none(attrs["minSdkVersion"])
                if "targetSdkVersion" in attrs:
                    target_sdk = _parse_int_or_none(attrs["targetSdkVersion"])
            elif parent == "manifest" and elem_name in ("uses-permission", "uses-permission-sdk-23"):
                perm = attrs.get("name", "").strip()
                if perm and perm not in permissions:
                    permissions.append(perm)
            elif parent == "manifest" and elem_name == "application":
                app_enabled = _parse_bool_or_none(attrs.get("enabled"))
                app_permission = attrs.get("permission")
            elif stack[:2] == ["manifest", "application"] and len(stack) == 3 and elem_name in ("activity", "activity-alias", "service", "receiver"):
                raw_name = attrs.get("name", "").strip()
                if raw_name:
                    comp_record = {
                        "kind": elem_name,
                        "raw_name": raw_name,
                        "exported": _parse_bool_or_none(attrs.get("exported")),
                        "enabled": False if app_enabled is False else _parse_bool_or_none(attrs.get("enabled")),
                        "permission": (attrs.get("permission", app_permission or "")).strip() or None,
                        "target_activity": attrs.get("targetActivity", "").strip() or None,
                        "filters": [],
                    }
                    raw_components.append(comp_record)
                    current_comp = comp_record
            elif (
                current_comp is not None
                and parent in ("activity", "activity-alias", "service", "receiver")
                and elem_name == "intent-filter"
            ):
                flt: dict[str, list[str]] = {"actions": [], "categories": []}
                current_comp["filters"].append(flt)
                current_filter = flt
            elif current_filter is not None and parent == "intent-filter" and elem_name == "action":
                act = attrs.get("name", "").strip()
                if act and act not in current_filter["actions"]:
                    current_filter["actions"].append(act)
            elif current_filter is not None and parent == "intent-filter" and elem_name == "category":
                cat = attrs.get("name", "").strip()
                if cat and cat not in current_filter["categories"]:
                    current_filter["categories"].append(cat)

        elif c_type == _RES_XML_END_ELEMENT_TYPE:
            if c_header != 16 or cursor + 24 > cursor + c_size:
                reject("E_SCHEMA", "Truncated AXML END_ELEMENT chunk", location)
            name_idx = struct.unpack_from("<I", data, cursor + 20)[0]
            end_raw = _axml_string(strings, name_idx)
            end_name = end_raw.split(":")[-1] if end_raw else ""
            if not stack or stack[-1] != end_name:
                reject("E_SCHEMA", f"Mismatched AXML closing element </{end_name}>", location)
            stack.pop()
            if end_name in ("activity", "activity-alias", "service", "receiver") and (
                not stack or stack[-1] == "application"
            ):
                current_comp = None
                current_filter = None
            elif end_name == "intent-filter" and stack and stack[-1] in (
                "activity",
                "activity-alias",
                "service",
                "receiver",
            ):
                current_filter = None
        elif c_type not in (
            _RES_XML_START_NAMESPACE_TYPE,
            _RES_XML_END_NAMESPACE_TYPE,
            _RES_XML_CDATA_TYPE,
        ):
            reject("E_SCHEMA", f"Unsupported or corrupt AXML chunk type 0x{c_type:04x}", location)

        cursor += c_size

    if not manifest_seen or stack:
        reject("E_SCHEMA", "Incomplete or missing <manifest> tree in binary AXML", location)
    if not raw_package:
        reject("E_SCHEMA", "AndroidManifest.xml is missing <manifest package=...>", location)
    assert raw_package is not None
    package = validate_package_name(raw_package, f"{location}:manifest.package")

    activities: list[ApkComponent] = []
    services: list[ApkComponent] = []
    receivers: list[ApkComponent] = []
    for item in raw_components:
        comp_name = _resolve_component_name(item["raw_name"], package)
        if not comp_name:
            continue
        filters = tuple(
            IntentFilterSpec(actions=tuple(f["actions"]), categories=tuple(f["categories"]))
            for f in item["filters"]
        )
        comp = ApkComponent(
            name=comp_name,
            kind=item["kind"],
            exported=item["exported"],
            enabled=item["enabled"],
            permission=item["permission"],
            intent_filters=filters,
            target_activity=_resolve_component_name(item["target_activity"], package),
        )
        if item["kind"] in ("activity", "activity-alias"):
            activities.append(comp)
        elif item["kind"] == "service":
            services.append(comp)
        else:
            receivers.append(comp)

    return {
        "format": "axml",
        "package": package,
        "version_code": version_code,
        "version_name": version_name,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "permissions": tuple(permissions),
        "activities": tuple(activities),
        "services": tuple(services),
        "receivers": tuple(receivers),
    }


def parse_manifest_bytes(data: bytes, location: str = "AndroidManifest.xml") -> dict[str, Any]:
    """Parse AndroidManifest.xml bytes (compiled binary AXML or text XML)."""
    if not data:
        reject("E_SCHEMA", "AndroidManifest.xml is empty", location)
    if len(data) > MAX_MANIFEST_BYTES:
        reject("E_LIMIT", f"AndroidManifest.xml exceeds {MAX_MANIFEST_BYTES} bytes", location)

    if len(data) >= 2 and data[:2] == b"\x03\x00":
        return _parse_axml(data, location)

    text: str | None = None
    for encoding in ("utf-8-sig", "utf-16", "utf-8"):
        try:
            candidate = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "<" in candidate:
            text = candidate
            break
    if text is None:
        reject("E_SCHEMA", "Unrecognized or corrupt AndroidManifest.xml encoding", location)
    assert text is not None
    return _parse_text_xml(text, location)


def _select_launcher_activity(activities: tuple[ApkComponent, ...]) -> tuple[str | None, str | None]:
    """Select a unique launcher, preferring LAUNCHER over LEANBACK_LAUNCHER."""
    eligible = [comp for comp in activities if comp.enabled is not False and comp.is_exported]
    for category, resolution in ((_LAUNCHER_CATEGORY, "main_launcher"),
                                 (_LEANBACK_CATEGORY, "main_fallback")):
        candidates = [comp.name for comp in eligible if any(
            _MAIN_ACTION in flt.actions and category in flt.categories
            for flt in comp.intent_filters
        )]
        if len(candidates) > 1:
            return None, "ambiguous"
        if candidates:
            return candidates[0], resolution

    return None, None


def inspect_apk_manifest(
    apk_path: str | Path,
    *,
    require_launcher: bool = False,
) -> ApkManifest:
    """Safely inspect an APK archive and extract AndroidManifest.xml metadata."""
    resolved, apk_sha256, data = _read_apk_manifest_bytes(apk_path)
    loc = str(resolved)
    parsed = parse_manifest_bytes(data, loc)

    activities: tuple[ApkComponent, ...] = parsed["activities"]
    services: tuple[ApkComponent, ...] = parsed["services"]
    receivers: tuple[ApkComponent, ...] = parsed["receivers"]

    launcher_activity, launcher_resolution = _select_launcher_activity(activities)
    if require_launcher and launcher_activity is None:
        reason = "Multiple launcher activities found" if launcher_resolution == "ambiguous" else "No launcher activity found"
        reject(
            "E_SCHEMA",
            f"{reason} in AndroidManifest.xml; scaffold requires a unique enabled, exported MAIN+LAUNCHER "
            "(or MAIN+LEANBACK_LAUNCHER) activity. Inspect the activities and manually author a Scenario v1 "
            "with the intended package_name and activity, then run validate before device use.",
            loc,
        )

    return ApkManifest(
        apk_path=loc,
        apk_sha256=apk_sha256,
        manifest_format=parsed["format"],
        package=parsed["package"],
        version_code=parsed["version_code"],
        version_name=parsed["version_name"],
        min_sdk=parsed["min_sdk"],
        target_sdk=parsed["target_sdk"],
        launcher_activity=launcher_activity,
        launcher_resolution=launcher_resolution,
        exported_activities=tuple(c.name for c in activities if c.is_exported and c.enabled is not False),
        exported_services=tuple(c.name for c in services if c.is_exported and c.enabled is not False),
        exported_receivers=tuple(c.name for c in receivers if c.is_exported and c.enabled is not False),
        permissions=parsed["permissions"],
        activities=activities,
        services=services,
        receivers=receivers,
    )
