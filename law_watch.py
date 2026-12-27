"""Check registered Taiwan statutes against the official text. No publication privileges."""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import http.client
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

from load_library import RAG_DIR, signed_headers

ERP = "https://udtlppnrugmtzhigdsxo.supabase.co/functions/v1/knowledge-law-watch"
SIGNING_ENV_NAME = "KNOWLEDGE_LAW_WATCH_SECRET"
BASE = "https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode="
MAX_BYTES = 8 * 1024 * 1024
# Extract an official statute ID, never fetch the URL supplied by a user.
REFERENCE = re.compile(
    r"https://law\.moj\.gov\.tw/LawClass/Law(?:All|Single|History|Search)\.aspx"
    r"\?pcode=([A-Z]\d{7})(?:&flno=\d{1,5}(?:-\d{1,4})?)?(?:#[A-Za-z0-9_-]{1,32})?",
    re.ASCII | re.IGNORECASE,
)
FAILURES = ("unsupported_reference", "network", "invalid_response", "source_unavailable", "invalid_revision", "unverified")


class Failure(Exception):
    """Only predefined codes are logged or returned."""


def code_of(reference):
    match = REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    if not match:
        raise Failure("unsupported_reference")
    return match[1].upper()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(request, *, media, size):
    # Do not inherit caller proxy/cookie state, and never follow a redirect with credentials.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(request, timeout=20) as response:
            if response.status != 200 or response.headers.get_content_type() != media:
                raise Failure("invalid_response")
            data = response.read(size + 1)
            if len(data) > size:
                raise Failure("invalid_response")
            return data.decode("utf-8-sig")
    except urllib.error.HTTPError as error:
        if request.full_url == ERP and error.code == 409:
            raise Failure("stale") from None
        raise Failure("source_unavailable") from None
    except (OSError, http.client.HTTPException):
        raise Failure("network") from None
    except (ValueError, UnicodeError):
        raise Failure("invalid_response") from None


def rpc(secret, command):
    body = json.dumps(command, separators=(",", ":")).encode()
    headers = signed_headers(secret, body)
    headers["X-Core-Module"] = "lawwatch"
    request = urllib.request.Request(ERP, body, headers, method="POST")
    try:
        data = json.loads(read(request, media="application/json", size=2 * 1024 * 1024))
        if not isinstance(data, dict):
            raise Failure("erp")
        return data
    except (Failure, ValueError) as error:
        if isinstance(error, Failure) and str(error) == "stale" and command["action"] == "report":
            return {"status": "skipped", "tasks": 0}
        raise Failure("erp") from None


def compact(value):
    return "".join(unicodedata.normalize("NFKC", value).split())


class LawPage(HTMLParser):
    """Only the title, official revision field and numbered body count; ignore menus and counters."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.date, self.text = [], [], []
        self.in_name = self.in_date = False
        self.body_depth = 0
        self.code = None
        self.numbers = 0
        self.has_body = False
        self.skip = False

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        if tag in {"script", "style"}:
            self.skip = True
        if tag == "a" and props.get("id") == "hlLawName":
            self.in_name = True
            link = props.get("href", "")
            if link and link.startswith("LawAll.aspx?"):
                link = "https://law.moj.gov.tw/LawClass/" + link
            self.code = code_of(link)
        if tag == "tr" and props.get("id") == "trLNNDate":
            self.in_date = True
        if tag == "div":
            classes = (props.get("class") or "").split()
            if "law-reg-content" in classes:
                self.has_body = True
            if self.body_depth or "law-reg-content" in classes:
                self.body_depth += 1
                if "col-no" in classes:
                    self.numbers += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip = False
        elif tag == "a":
            self.in_name = False
        elif tag == "tr":
            self.in_date = False
        elif tag == "div" and self.body_depth:
            self.body_depth -= 1

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_name:
            self.title.append(data)
        if self.in_date:
            self.date.append(data)
        if self.body_depth:
            self.text.append(data)


def parse(html, code):
    page = LawPage()
    try:
        page.feed(html)
        page.close()
    except (ValueError, AssertionError):
        raise Failure("invalid_response") from None
    title = compact("".join(page.title))
    article = compact("".join(page.text))
    if (page.code != code or not title or not page.has_body or page.body_depth
            or not article or not page.numbers):
        raise Failure("unverified")
    found = re.fullmatch(r"(修正|公布|發布|公發布|制定|廢止)日期:民國([0-9]{1,3})年([0-9]{1,2})月([0-9]{1,2})日",
                         compact("".join(page.date)))
    if not found:
        raise Failure("invalid_revision")
    try:
        date = dt.date(1911 + int(found[2]), int(found[3]), int(found[4]))
    except ValueError:
        raise Failure("invalid_revision") from None
    if date.year < 1912 or date > dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date():
        raise Failure("invalid_revision")
    fingerprint = hashlib.sha256("\n".join((title, found[1], article)).encode()).hexdigest()
    return title, article, date.isoformat(), fingerprint, found[1] == "廢止"


def fetch_law(code):
    if not re.fullmatch(r"[A-Z][0-9]{7}", code):
        raise Failure("unsupported_reference")
    request = urllib.request.Request(BASE + code, headers={"Accept": "text/html", "User-Agent": "Suiyue-Regulation-Watch/1"})
    return parse(read(request, media="text/html", size=MAX_BYTES), code)


def observe(item, cache):
    code = code_of(item["reference"])
    if code not in cache:
        if cache:
            time.sleep(1)
        try:
            cache[code] = fetch_law(code)
        except Failure as exc:
            cache[code] = str(exc)
    if isinstance(cache[code], str):
        raise Failure(cache[code])
    title, article, observed, digest, repealed = cache[code]
    if compact(item["title"]).strip("《》") != title:
        raise Failure("unverified")
    return {"date": observed, "fingerprint": digest,
            "matches": not repealed and compact(item["excerpt"]) in article}


def run(secret):
    if not secret or len(secret.strip()) < 32:
        raise Failure("configuration")
    after = None
    totals = dict.fromkeys(("baseline", "changed", "unchanged", "failed", "skipped", "tasks"), 0)
    while True:
        items = rpc(secret, {"action": "list", "after": after}).get("items")
        if not isinstance(items, list) or len(items) > 50:
            raise Failure("erp")
        cache = {}
        for item in items:
            source = str(uuid.UUID(item["id"]))
            if after and after >= source:
                raise Failure("erp")
            after = source
            report = {"action": "report", "source": source, "previous": item["previous"]}
            try:
                report.update(observe(item, cache))
            except Failure as error:
                if str(error) not in FAILURES:
                    raise
                report["reason"] = str(error)
            result = rpc(secret, report)
            if result.get("status") not in ("baseline", "changed", "unchanged", "failed", "skipped"):
                raise Failure("erp")
            totals[result["status"]] += 1
            totals["tasks"] += int(result["tasks"])
        if len(items) < 50:
            return totals


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    path = parser.parse_args().config
    try:
        if not path.is_absolute() or path.resolve().is_relative_to(RAG_DIR) or path.is_symlink():
            raise Failure("configuration")
        with path.open("r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 2048:
                raise Failure("configuration")
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            key, sep, value = stream.read().strip().partition("=")
            if key != SIGNING_ENV_NAME or not sep or "\n" in value:
                raise Failure("configuration")
            totals = run(value.strip())
        print(json.dumps(totals, separators=(",", ":")))
        return 1 if totals["failed"] else 0
    except (Failure, OSError, ValueError, TypeError, KeyError):
        print("Law watch could not finish. Check credentials, network and ERP.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
