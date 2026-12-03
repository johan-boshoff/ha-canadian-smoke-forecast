"""Strict WMS metadata and GeoJSON validation, independent of HTTP."""
from datetime import datetime, timedelta
import json
import math
import re
from xml.etree.ElementTree import ParseError
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from .errors import InvalidResponse, MissingData, ServiceError, Unavailable
from .models import Capabilities, Dimension, Forecast, LAYER, Location, utc

NS = "{http://www.opengis.net/wms}"


def timestamp(value: str) -> datetime:
    try:
        return utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (ValueError, TypeError, AttributeError) as exc:
        raise InvalidResponse("Invalid or timezone-naive timestamp") from exc


def times(expression: str) -> tuple[datetime, ...]:
    """Expand comma lists and fixed ISO day/hour/minute/second intervals.

    Calendar months/years and open/current intervals are deliberately rejected.
    Expansion is capped to protect against malformed service metadata.
    """
    values = set()
    try:
        for part in expression.split(","):
            fields = part.strip().split("/")
            if len(fields) == 1:
                values.add(timestamp(fields[0]))
            elif len(fields) == 3:
                start, end = map(timestamp, fields[:2])
                match = re.fullmatch(r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?", fields[2])
                if not match:
                    raise ValueError()
                d, h, m, s = (float(x or 0) for x in match.groups())
                step = timedelta(days=d, hours=h, minutes=m, seconds=s)
                if step <= timedelta(0) or end < start:
                    raise ValueError()
                count = (end - start) // step + 1
                if count > 10000:
                    raise ValueError()
                values.update(start + i * step for i in range(count))
            else:
                raise ValueError()
            if len(values) > 10000:
                raise ValueError()
    except (ValueError, OverflowError) as exc:
        raise InvalidResponse("Unsupported or excessive time dimension") from exc
    if not values:
        raise InvalidResponse("Empty time dimension")
    return tuple(sorted(values))


def xml_root(body: bytes):
    try:
        root = fromstring(body)
    except (ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        # Unknown (LookupError) or multi-byte (ValueError) declared encodings
        # are upstream data defects, not programming errors.
        raise InvalidResponse("Invalid XML") from exc
    for node in root.iter() if root.tag.rsplit("}", 1)[-1] in {"ServiceExceptionReport", "ExceptionReport"} else ():
        if node.tag.rsplit("}", 1)[-1] in {"ServiceException", "Exception"}:
            code = node.get("code", node.get("exceptionCode", ""))
            if code in {"InvalidDimensionValue", "MissingDimensionValue"} or (code == "NoMatch" and node.get("locator", "").lower() in {"time", "reference_time", "dim_reference_time"}):
                raise Unavailable("Service rejected forecast dimensions")
            raise ServiceError("OGC service exception")
    return root


def capabilities(body: bytes, retrieved_at: datetime) -> Capabilities:
    root = xml_root(body)
    if root.tag != NS + "WMS_Capabilities" or root.get("version") != "1.3.0":
        raise InvalidResponse("Expected WMS 1.3.0 capabilities")
    matches = []
    # Iterative walk: hostile nesting depth must not exhaust the Python stack.
    pending = [(node, {}) for node in reversed(root.findall(f"{NS}Capability/{NS}Layer"))]
    while pending:
        node, inherited = pending.pop()
        dimensions = dict(inherited)
        for dim in node.findall(NS + "Dimension"):
            dimensions[dim.get("name", "").lower()] = dim
        if node.findtext(NS + "Name") == LAYER:
            matches.append(dimensions)
        pending.extend((child, dimensions) for child in reversed(node.findall(NS + "Layer")))
    if len(matches) != 1:
        raise InvalidResponse("Expected exactly one smoke layer")
    def dimension(name):
        node = matches[0].get(name)
        if node is None or node.get("units", "").upper() != "ISO8601":
            raise InvalidResponse("Missing or unsupported time dimension")
        expression = (node.text or "").strip()
        return Dimension(expression, times(expression), timestamp(node.get("default")) if node.get("default") else None)
    return Capabilities(LAYER, dimension("time"), dimension("reference_time"), utc(retrieved_at))


def forecast(body: bytes, location: Location, valid: datetime, run: datetime, retrieved_at: datetime) -> Forecast:
    # WMS errors arrive as XML. Parse it so xml_root raises the matching service
    # error; any other XML is an invalid response.
    if body.lstrip().startswith(b"<"):
        xml_root(body)
        raise InvalidResponse("Expected GeoJSON, received XML")
    try:
        data = json.loads(body)
    except RecursionError as exc:
        raise InvalidResponse("GeoJSON nesting exceeds parser limit") from exc
    except ValueError as exc:
        raise InvalidResponse("Malformed GeoJSON forecast") from exc
    try:
        if data["type"] != "FeatureCollection" or data["layer"] != LAYER or not isinstance(data["features"], list):
            raise ValueError()
        if not data["features"]:
            raise MissingData("No feature at requested location")
        if len(data["features"]) != 1:
            raise ValueError()
        feature = data["features"][0]
        if feature["type"] != "Feature" or feature["geometry"]["type"] != "Point":
            raise ValueError()
        lon, lat = feature["geometry"]["coordinates"]
        sampled = Location(lat, lon)
        props = feature["properties"]
        actual_time = timestamp(props["time"])
        actual_run = timestamp(props["dim_reference_time"])
        if actual_time != utc(valid) or actual_run != utc(run):
            raise InvalidResponse("Returned forecast time or model run does not match request")
        # GeoMet reports kg/m³ (1 kg/m³ = 10⁹ µg/m³); the converted value must be
        # finite too.
        value = props["value"]
        if value is None:
            raise MissingData("Null concentration")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or not math.isfinite(value * 1e9):
            raise ValueError()
        title = props.get("title_en")
        classification = props.get("class")
        if title is not None and (not isinstance(title, str) or not any(unit in title for unit in ("[kg/m³]", "[kg/m3]"))):
            raise InvalidResponse("Unexpected source unit metadata")
        if classification is not None and not isinstance(classification, str):
            raise ValueError()
        return Forecast(actual_time, actual_run, location, sampled, value, value * 1e9, title, classification, utc(retrieved_at))
    except (KeyError, TypeError, ValueError, OverflowError, UnicodeError) as exc:
        raise InvalidResponse("Malformed GeoJSON forecast") from exc
