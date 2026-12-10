import base64
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from icalendar import Calendar

DAV = "{DAV:}"
CALDAV = "{urn:ietf:params:xml:ns:caldav}"
MAX_RESPONSE = 16 * 1024 * 1024
QUERY = b"""<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><c:calendar-data/></d:prop>
  <c:filter><c:comp-filter name="VCALENDAR">
    <c:comp-filter name="VTODO"/>
  </c:comp-filter></c:filter>
</c:calendar-query>"""


class CalendarError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CalDAV:
    def __init__(self, url, username, password, home_url=None):
        parts = urlsplit(home_url or url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Set CALDAV_URL or CALDAV_HOME_URL to an HTTP(S) URL")
        self.url = parts.geturl()
        self.home_url = self.url if home_url else None
        self.origin = (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.authorization = f"Basic {credentials}"
        self.opener = build_opener(NoRedirects())

    def resolve(self, base, href):
        try:
            parts = urlsplit(urljoin(base, href))
            origin = (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        except ValueError as error:
            raise CalendarError("CalDAV returned an invalid URL.") from error
        if origin != self.origin or parts.username is not None or parts.query or parts.fragment:
            raise CalendarError("CalDAV returned a URL outside the configured server.")
        return parts

    def resource_url(self, collection_url, href):
        parts = self.resolve(collection_url, href)
        collection = urlsplit(collection_url)
        name = unquote(parts.path.removeprefix(collection.path))
        if (
            not parts.path.startswith(collection.path)
            or not name
            or name in {".", ".."}
            or any(char in name for char in "/\\")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise CalendarError("CalDAV returned an invalid task URL.")
        return urlunsplit(parts)

    def request(self, method, url, data=None, **headers):
        req = Request(
            url, data=data, method=method,
            headers={"Authorization": self.authorization, **headers},
        )
        try:
            with self.opener.open(req, timeout=15) as response:
                body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise CalendarError("The CalDAV response was too large.")
                return response.status, response.headers, body
        except HTTPError as error:
            with error:
                if method in {"PUT", "DELETE"} and error.code in {404, 412}:
                    raise CalendarError(
                        "The task changed or was removed. Return to the task list and try again.",
                        409,
                    ) from error
                if method == "GET" and error.code == 404:
                    raise CalendarError("This task no longer exists.", 404) from error
                raise CalendarError(f"CalDAV returned HTTP {error.code}.") from error
        except (URLError, OSError, HTTPException) as error:
            raise CalendarError("Could not reach the CalDAV server.") from error

    def multistatus(self, method, url, query, depth):
        status, _, body = self.request(method, url, query, **{
            "Content-Type": "application/xml; charset=utf-8", "Depth": depth,
        })
        try:
            root = ElementTree.fromstring(body)
        except (ElementTree.ParseError, DefusedXmlException) as error:
            raise CalendarError("CalDAV returned invalid XML.") from error
        if status != 207 or root.tag != DAV + "multistatus":
            raise CalendarError("CalDAV returned an unexpected discovery or task response.")

        results = []
        for response in root.findall(DAV + "response"):
            href = response.findtext(DAV + "href")
            properties = {}
            for propstat in response.findall(DAV + "propstat"):
                code = propstat.findtext(DAV + "status", "").split()[1:2]
                prop = propstat.find(DAV + "prop")
                if code == ["200"] and prop is not None:
                    properties.update((element.tag, element) for element in prop)
            results.append((href, properties))
        return results

    def discover_lists(self):
        homes = [self.home_url] if self.home_url else self.discover_homes()
        query = b"""<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:prop><d:resourcetype/><d:displayname/><c:supported-calendar-component-set/></d:prop>
        </d:propfind>"""
        collections = {}
        for home in homes:
            for href, properties in self.multistatus("PROPFIND", home, query, "1"):
                resource_type = properties.get(DAV + "resourcetype")
                if resource_type is None or resource_type.find(CALDAV + "calendar") is None:
                    continue
                components = properties.get(CALDAV + "supported-calendar-component-set")
                if components is not None and components.find(f'{CALDAV}comp[@name="VTODO"]') is None:
                    continue
                if not href:
                    raise CalendarError("CalDAV omitted a task list URL.")
                parts = self.resolve(home, href)
                path = parts.path.rstrip("/") + "/"
                url = parts._replace(path=path).geturl()
                displayname = properties.get(DAV + "displayname")
                name = displayname.text if displayname is not None else None
                collections[url] = name or unquote(path.strip("/").rsplit("/", 1)[-1]) or "Tasks"
        return sorted(collections.items(), key=lambda entry: (entry[1].casefold(), entry[0]))

    def discover_homes(self):
        query = b"""<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:prop><d:current-user-principal/><c:calendar-home-set/></d:prop>
        </d:propfind>"""
        url = self.url
        for _ in range(2):
            for _, properties in self.multistatus("PROPFIND", url, query, "0"):
                home_set = properties.get(CALDAV + "calendar-home-set")
                if home_set is not None:
                    homes = [self.resolve(url, href.text).geturl()
                             for href in home_set.findall(DAV + "href") if href.text]
                    if homes:
                        return homes
                principal = properties.get(DAV + "current-user-principal")
                href = principal.findtext(DAV + "href") if principal is not None else None
                if href:
                    url = self.resolve(url, href).geturl()
                    break
            else:
                break
        raise CalendarError("CalDAV did not advertise a calendar home. Check the configured DAV URL.")

    def list_tasks(self, collection_url):
        tasks = []
        for href, properties in self.multistatus("REPORT", collection_url, QUERY, "1"):
            data = properties.get(CALDAV + "calendar-data")
            if not href or data is None or not data.text:
                raise CalendarError("CalDAV could not return data for a task.")
            _, task = parse_task(data.text)
            tasks.append((self.resource_url(collection_url, href), task))
        return tasks

    def get_task(self, url):
        _, headers, body = self.request("GET", url)
        calendar, task = parse_task(body)
        return calendar, task, headers.get("ETag", "")

    def save(self, url, calendar, condition):
        self.request("PUT", url, calendar.to_ical(), **{
            "Content-Type": "text/calendar; charset=utf-8", **condition,
        })

    def delete(self, url, etag):
        self.request("DELETE", url, **{"If-Match": etag})


def parse_task(data):
    try:
        calendar = Calendar.from_ical(data)
    except (ValueError, TypeError) as error:
        raise CalendarError("CalDAV returned invalid iCalendar data.") from error
    tasks = calendar.walk("VTODO")
    if not tasks:
        raise CalendarError("The resource does not contain a task.")
    master = next((task for task in tasks if "RECURRENCE-ID" not in task), None)
    return calendar, master if master is not None else tasks[0]


def strong_etag(etag):
    return re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag) is not None
