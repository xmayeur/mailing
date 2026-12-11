"""Pre-send spam-risk checks for a built mailing message.

Runs offline heuristics and an optional SpamAssassin score on a fully built
MIME message, before any mail leaves the machine:

- DNS: SPF, DKIM and DMARC records of the sender's domain
- Headers: Message-ID, From display name, List-Unsubscribe, subject wording
- Content: HTML-only body, size (Gmail clips above ~102 KB), image/text ratio
- Links: URL shorteners, plain http, raw IP hosts, deceptive anchor text
- Attachments: executable or script file types
- SpamAssassin: local ``spamc`` (on PATH, or in a running ``spamd`` Docker
  container); otherwise, only when the user
  opts in, Postmark's free hosted SpamAssassin API (sends the content out)

No check can guarantee inbox placement: receivers also weigh sender/IP
reputation and recipient engagement, which are not visible from here.
"""

from __future__ import annotations

import re
import shutil
import subprocess  # noqa: S404 — runs the local spamc binary with a fixed argv
import urllib.parse
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr
from enum import Enum
from typing import Any

import dns.exception
import dns.resolver
import requests
from bs4 import BeautifulSoup

POSTMARK_SPAMCHECK_URL = "https://spamcheck.postmarkapp.com/filter"
SPAMASSASSIN_DEFAULT_THRESHOLD = 5.0
DNS_TIMEOUT_SECONDS = 5.0
SPAMC_TIMEOUT_SECONDS = 60
DOCKER_PROBE_TIMEOUT_SECONDS = 10
SPAMD_CONTAINER = "spamd"
REMOTE_TIMEOUT_SECONDS = 30

GMAIL_CLIP_BYTES = 102 * 1024
MAX_MESSAGE_BYTES = 10 * 1024 * 1024
BULKY_MESSAGE_BYTES = 1024 * 1024
LARGE_ATTACHMENT_BYTES = 500 * 1024
# SpamAssassin's HTML_IMAGE_ONLY_04 to _32 rules fire on HTML with images and
# under 3200 bytes of text; the ranges below 1200 bytes carry the heavy scores.
MIN_HTML_TEXT_WITH_IMAGES = 1200
UNSUBSCRIBE_WORDS_RE = re.compile(
    r"unsubscribe|d[ée]sinscri|d[ée]sabonn|uitschrijven|afmelden|abmelden|opt[- ]out", re.IGNORECASE
)
SUBJECT_MAX_LEN = 78

COMMON_DKIM_SELECTORS = (
    "default",
    "google",
    "selector1",
    "selector2",
    "k1",
    "mail",
    "dkim",
    "s1",
    "s2",
    "ovhmo-selector-1",
    "ovhmo-selector-2",
    "mxvault",
    # Gmail / Google Workspace consumer keys use dated selectors
    "20230601",
    "20221208",
    "20210112",
)
FREE_MAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "yahoo.fr",
        "hotmail.com",
        "hotmail.fr",
        "outlook.com",
        "outlook.fr",
        "live.com",
        "aol.com",
        "icloud.com",
        "gmx.com",
        "orange.fr",
        "free.fr",
        "skynet.be",
        "telenet.be",
    }
)
URL_SHORTENERS = frozenset(
    {"bit.ly", "tinyurl.com", "goo.gl", "ow.ly", "t.co", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at"}
)
RISKY_ATTACHMENT_EXTENSIONS = frozenset(
    {".exe", ".bat", ".cmd", ".com", ".scr", ".js", ".vbs", ".jar", ".msi", ".ps1", ".sh", ".hta", ".iso", ".lnk"}
)
SPAM_TRIGGER_WORDS = (
    "free",
    "gratuit",
    "urgent",
    "winner",
    "gagnant",
    "cash",
    "100%",
    "click here",
    "cliquez ici",
    "act now",
    "limited time",
    "offre exclusive",
    "risk-free",
    "guarantee",
    "garanti",
)

_IP_HOST_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$|^\[?[0-9a-f:]+\]?$", re.IGNORECASE)
_URLISH_TEXT_RE = re.compile(r"^(https?://)?([a-z0-9-]+\.)+[a-z]{2,}(/\S*)?$", re.IGNORECASE)


class Status(Enum):
    """Outcome of a single check, ordered by severity."""

    PASS = "PASS"
    SKIP = "SKIP"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass
class CheckResult:
    """One line of the spam-check report."""

    name: str
    status: Status
    detail: str


@dataclass
class SpamCheckOptions:
    """Inputs the checks need beyond the message itself."""

    sender: str
    smtp_host: str | None = None
    dkim_selector: str | None = None
    allow_remote: bool = False
    check_dns: bool = True


@dataclass
class SpamReport:
    """Collected check results, plus the SpamAssassin rules that fired."""

    results: list[CheckResult] = field(default_factory=list)
    spamassassin_rules: list[str] = field(default_factory=list)

    @property
    def has_failures(self) -> bool:
        """True when at least one check failed."""
        return any(r.status is Status.FAIL for r in self.results)

    def count(self, status: Status) -> int:
        """Number of results with *status*."""
        return sum(1 for r in self.results if r.status is status)

    def format(self) -> str:
        """Render the report as plain text for the terminal."""
        lines = ["Spam check report", "=" * 17]
        width = max((len(r.name) for r in self.results), default=10)
        lines += [f"[{r.status.value:<4}] {r.name:<{width}}  {r.detail}" for r in self.results]
        if self.spamassassin_rules:
            lines += ["", "SpamAssassin rules that fired:"] + [f"  {rule}" for rule in self.spamassassin_rules]
        lines += [
            "",
            f"{self.count(Status.FAIL)} fail, {self.count(Status.WARN)} warn, "
            f"{self.count(Status.PASS)} pass, {self.count(Status.SKIP)} skipped",
            "Note: inbox placement also depends on sender/IP reputation, which this check cannot see.",
        ]
        return "\n".join(lines)


# --------------------------------------------------------------------------- DNS


def _txt_records(name: str) -> list[str]:
    """Return the TXT records of *name*, joined per record; [] when none exist."""
    resolver = dns.resolver.Resolver()
    resolver.lifetime = DNS_TIMEOUT_SECONDS
    try:
        answer = resolver.resolve(name, "TXT")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        return []
    return [b"".join(rdata.strings).decode(errors="replace") for rdata in answer]


def _sender_domain(sender: str) -> str:
    return parseaddr(sender)[1].rpartition("@")[2].lower()


def check_spf(domain: str) -> CheckResult:
    """SPF record must exist and must not allow everyone (+all)."""
    spf = [r for r in _txt_records(domain) if r.lower().startswith("v=spf1")]
    if not spf:
        return CheckResult("SPF", Status.FAIL, f"no SPF record on {domain}")
    if len(spf) > 1:
        return CheckResult("SPF", Status.FAIL, f"{len(spf)} SPF records on {domain} (must be exactly one)")
    record = spf[0].lower()
    if "+all" in record.split():
        return CheckResult("SPF", Status.FAIL, f"'+all' lets anyone send as {domain}: {spf[0]}")
    # A redirect= modifier delegates the whole policy, including its 'all' ending.
    if "?all" in record.split() or not (re.search(r"[~-]all\b", record) or "redirect=" in record):
        return CheckResult("SPF", Status.WARN, f"no '~all' or '-all' ending: {spf[0]}")
    return CheckResult("SPF", Status.PASS, spf[0])


def check_dmarc(domain: str) -> CheckResult:
    """A DMARC record is required by Gmail and Yahoo for bulk senders."""
    dmarc = [r for r in _txt_records(f"_dmarc.{domain}") if r.lower().startswith("v=dmarc1")]
    if not dmarc:
        return CheckResult("DMARC", Status.FAIL, f"no DMARC record at _dmarc.{domain}")
    if "rua=" not in dmarc[0].lower():
        return CheckResult(
            "DMARC", Status.WARN, f"no rua= address, so no reports on how receivers judge you: {dmarc[0]}"
        )
    return CheckResult("DMARC", Status.PASS, dmarc[0])


def check_dkim(domain: str, selector: str | None) -> CheckResult:
    """Look up the DKIM public key, at the configured selector or at common ones."""
    selectors = (selector,) if selector else COMMON_DKIM_SELECTORS
    for sel in selectors:
        if any("p=" in r for r in _txt_records(f"{sel}._domainkey.{domain}")):
            return CheckResult("DKIM", Status.PASS, f"key found at {sel}._domainkey.{domain}")
    if selector:
        return CheckResult("DKIM", Status.FAIL, f"no DKIM key at {selector}._domainkey.{domain}")
    return CheckResult(
        "DKIM",
        Status.WARN,
        "no key at common selectors; set 'dkim_selector' in the profile to check the real one",
    )


def check_free_mail_relay(domain: str, smtp_host: str | None) -> CheckResult | None:
    """A free-mail From address relayed through another provider fails DMARC alignment."""
    if domain not in FREE_MAIL_DOMAINS or not smtp_host:
        return None
    provider = domain.split(".")[0]
    if provider in smtp_host.lower() or (domain in ("gmail.com", "googlemail.com") and "google" in smtp_host.lower()):
        return CheckResult("From domain", Status.PASS, f"{domain} sent through its own servers")
    return CheckResult(
        "From domain",
        Status.FAIL,
        f"{domain} address sent through {smtp_host}: fails DMARC, use an address of your own domain",
    )


def run_dns_checks(options: SpamCheckOptions) -> list[CheckResult]:
    """Run the SPF, DKIM and DMARC checks on the sender's domain."""
    domain = _sender_domain(options.sender)
    if not domain:
        return [CheckResult("DNS", Status.FAIL, f"cannot read a domain from sender {options.sender!r}")]
    results: list[CheckResult] = []
    relay = check_free_mail_relay(domain, options.smtp_host)
    if relay:
        results.append(relay)
    try:
        results += [check_spf(domain), check_dkim(domain, options.dkim_selector), check_dmarc(domain)]
    except dns.exception.DNSException as e:
        results.append(CheckResult("DNS", Status.SKIP, f"DNS lookup failed: {e}"))
    return results


# ----------------------------------------------------------------------- headers


def check_subject(subject: str) -> list[CheckResult]:
    """Flag subject lines with classic spam traits."""
    if not subject.strip():
        return [CheckResult("Subject", Status.FAIL, "empty subject")]
    problems = []
    letters = [c for c in subject if c.isalpha()]
    if len(letters) >= 8 and sum(c.isupper() for c in letters) / len(letters) > 0.5:
        problems.append("mostly capital letters")
    if re.search(r"[!?]{2,}|\${2,}|€{2,}", subject):
        problems.append("repeated !, ?, $ or €")
    words = [w for w in SPAM_TRIGGER_WORDS if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", subject, re.IGNORECASE)]
    if words:
        problems.append(f"trigger words: {', '.join(words)}")
    if len(subject) > SUBJECT_MAX_LEN:
        problems.append(f"{len(subject)} characters (keep under {SUBJECT_MAX_LEN})")
    if problems:
        return [CheckResult("Subject", Status.WARN, "; ".join(problems))]
    return [CheckResult("Subject", Status.PASS, subject)]


def _header_text(msg: Message, name: str) -> str:
    """Return header *name* with RFC 2047 encoded words decoded."""
    raw = msg.get(name)
    if raw is None:
        return ""
    try:
        return str(make_header(decode_header(str(raw))))
    except (UnicodeDecodeError, LookupError, ValueError):
        return str(raw)


def check_headers(msg: Message) -> list[CheckResult]:
    """Check the headers receivers use to judge bulk mail."""
    results = check_subject(_header_text(msg, "Subject"))
    from_header = _header_text(msg, "From")
    name, _addr = parseaddr(from_header)
    results.append(
        CheckResult("From", Status.PASS, from_header)
        if name
        else CheckResult("From", Status.WARN, "no display name in From")
    )
    results.append(
        CheckResult("Message-ID", Status.PASS, "present")
        if msg.get("Message-ID")
        else CheckResult("Message-ID", Status.WARN, "missing (set by some servers, scored by others)")
    )
    results.append(
        CheckResult("List-Id", Status.PASS, _header_text(msg, "List-Id"))
        if msg.get("List-Id")
        else CheckResult("List-Id", Status.WARN, "missing: SpamAssassin scores incomplete List-* headers")
    )
    results.append(_check_list_unsubscribe(msg))
    return results


def _check_list_unsubscribe(msg: Message) -> CheckResult:
    unsub = str(msg.get("List-Unsubscribe", ""))
    if not unsub:
        return CheckResult("List-Unsubscribe", Status.FAIL, "missing: required by Gmail and Yahoo for bulk mail")
    has_https = "<https://" in unsub
    if msg.get("List-Unsubscribe-Post") and not has_https:
        return CheckResult(
            "List-Unsubscribe",
            Status.WARN,
            "One-Click header without an https:// link (RFC 8058); set 'unsubscribe_url' in the profile",
        )
    if not has_https:
        return CheckResult("List-Unsubscribe", Status.WARN, "mailto only; one-click needs 'unsubscribe_url'")
    return CheckResult("List-Unsubscribe", Status.PASS, unsub)


# ----------------------------------------------------------------------- content


def _parts(msg: Message) -> tuple[list[str], list[str], int, list[tuple[str, int]]]:
    """Return (html bodies, text bodies, inline image count, attachment (filename, size) pairs)."""
    html: list[str] = []
    text: list[str] = []
    attachments: list[tuple[str, int]] = []
    images = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disposition = part.get_content_disposition()
        if disposition == "attachment":
            payload = part.get_payload(decode=True)
            size = len(payload) if isinstance(payload, bytes) else 0
            attachments.append((_filename(part), size))
        elif ctype == "text/html":
            html.append(_decoded(part))
        elif ctype == "text/plain":
            text.append(_decoded(part))
        elif ctype.startswith("image/"):
            images += 1
    return html, text, images, attachments


def _filename(part: Message) -> str:
    name = part.get_filename()
    return str(make_header(decode_header(name))) if name else "(unnamed)"


def _decoded(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    return payload.decode(part.get_content_charset() or "utf-8", errors="replace")


def check_content(msg: Message) -> list[CheckResult]:
    """Check body structure, size and image/text balance."""
    html, text, inline_images, attachments = _parts(msg)
    results: list[CheckResult] = []
    if html and not text:
        results.append(CheckResult("Plain-text part", Status.WARN, "HTML only, no text/plain alternative"))
    elif text:
        results.append(CheckResult("Plain-text part", Status.PASS, "present"))

    html_bytes = sum(len(h.encode()) for h in html)
    if html_bytes > GMAIL_CLIP_BYTES:
        results.append(CheckResult("HTML size", Status.WARN, f"{html_bytes // 1024} KB: Gmail clips HTML above 102 KB"))
    elif html:
        results.append(CheckResult("HTML size", Status.PASS, f"{html_bytes // 1024} KB"))

    results.append(_check_message_size(len(msg.as_bytes())))
    results.append(_check_image_ratio(html, inline_images))
    results.append(_check_attachments(attachments))
    results.append(_check_visible_unsubscribe(html, text))
    results += check_links(html)
    return results


def _check_message_size(total: int) -> CheckResult:
    mb = total / (1024 * 1024)
    if total > MAX_MESSAGE_BYTES:
        return CheckResult("Message size", Status.FAIL, f"{mb:.1f} MB: too large for bulk, some mailboxes reject it")
    if total > BULKY_MESSAGE_BYTES:
        return CheckResult(
            "Message size", Status.WARN, f"{mb:.1f} MB per copy: put large files on a website and link to them"
        )
    return CheckResult("Message size", Status.PASS, f"{total // 1024} KB")


def _check_visible_unsubscribe(html: list[str], text: list[str]) -> CheckResult:
    """Readers need an unsubscribe link they can see, not only the header one."""
    body = " ".join(BeautifulSoup(h, "html.parser").get_text(" ") for h in html) if html else " ".join(text)
    hrefs = " ".join(str(a["href"]) for h in html for a in BeautifulSoup(h, "html.parser").find_all("a", href=True))
    if UNSUBSCRIBE_WORDS_RE.search(body) or UNSUBSCRIBE_WORDS_RE.search(hrefs):
        return CheckResult("Unsubscribe in body", Status.PASS, "found")
    return CheckResult(
        "Unsubscribe in body", Status.WARN, "no visible unsubscribe line: add one at the bottom of the newsletter"
    )


def _visible_text(html: list[str]) -> tuple[str, int]:
    """Return the readable text and the number of <img> tags of the HTML bodies.

    Only the HTML is counted: SpamAssassin's image rules judge the HTML part,
    and the text/plain alternative would count the same words twice.
    """
    chunks: list[str] = []
    img_tags = 0
    for h in html:
        soup = BeautifulSoup(h, "html.parser")
        img_tags += len(soup.find_all("img"))
        for tag in soup(["style", "script", "head"]):
            tag.decompose()
        chunks.append(soup.get_text(" "))
    return re.sub(r"\s+", " ", " ".join(chunks)).strip(), img_tags


def _check_image_ratio(html: list[str], inline_images: int) -> CheckResult:
    visible, img_tags = _visible_text(html)
    images = max(img_tags, inline_images)
    if images and not visible:
        return CheckResult("Image/text ratio", Status.FAIL, f"{images} image(s) and no text")
    if images and len(visible.encode()) < MIN_HTML_TEXT_WITH_IMAGES:
        return CheckResult(
            "Image/text ratio",
            Status.WARN,
            f"{len(visible)} characters of text with {images} image(s): SpamAssassin HTML_IMAGE_ONLY rules "
            f"add up to ~2 points below {MIN_HTML_TEXT_WITH_IMAGES}",
        )
    return CheckResult("Image/text ratio", Status.PASS, f"{len(visible)} characters, {images} image(s)")


def _check_attachments(attachments: list[tuple[str, int]]) -> CheckResult:
    risky = [n for n, _size in attachments if any(n.lower().endswith(e) for e in RISKY_ATTACHMENT_EXTENSIONS)]
    if risky:
        return CheckResult("Attachments", Status.FAIL, f"blocked or risky types: {', '.join(risky)}")
    large = [f"{n} ({size / (1024 * 1024):.1f} MB)" for n, size in attachments if size > LARGE_ATTACHMENT_BYTES]
    if large:
        return CheckResult("Attachments", Status.WARN, f"large: {', '.join(large)}; link to it instead of attaching")
    return CheckResult("Attachments", Status.PASS, f"{len(attachments)} file(s)" if attachments else "none")


def _link_problem(href: str, anchor: str) -> tuple[Status, str] | None:
    """Return the most severe problem of one link, or None."""
    parsed = urllib.parse.urlparse(href)
    host = (parsed.hostname or "").lower()
    if _IP_HOST_RE.match(host):
        return Status.FAIL, f"raw IP address: {href}"
    if _URLISH_TEXT_RE.match(anchor):
        shown = urllib.parse.urlparse(anchor if "://" in anchor else f"http://{anchor}").hostname or ""
        if shown.lower().removeprefix("www.") != host.removeprefix("www."):
            return Status.FAIL, f"text shows {anchor} but links to {host}"
    if host.removeprefix("www.") in URL_SHORTENERS:
        return Status.WARN, f"URL shortener: {href}"
    if parsed.scheme == "http":
        return Status.WARN, f"not https: {href}"
    return None


def check_links(html: list[str]) -> list[CheckResult]:
    """Flag link patterns that phishing filters score."""
    problems: list[tuple[Status, str]] = []
    count = 0
    for h in html:
        for a in BeautifulSoup(h, "html.parser").find_all("a", href=True):
            href = str(a["href"]).strip()
            if not href.lower().startswith(("http://", "https://")):
                continue
            count += 1
            problem = _link_problem(href, a.get_text(strip=True))
            if problem:
                problems.append(problem)
    if not problems:
        return [CheckResult("Links", Status.PASS, f"{count} link(s)")]
    return [CheckResult("Links", status, detail) for status, detail in problems]


# ------------------------------------------------------------------ SpamAssassin


def _score_result(source: str, score: float, threshold: float) -> CheckResult:
    detail = f"{score:.1f} / {threshold:.1f} ({source})"
    if score >= threshold:
        return CheckResult("SpamAssassin", Status.FAIL, detail)
    if score >= threshold / 2:
        return CheckResult("SpamAssassin", Status.WARN, detail)
    return CheckResult("SpamAssassin", Status.PASS, detail)


def _fired_rules(report: str) -> list[str]:
    """Extract the 'pts rule description' lines that added points."""
    rules = []
    for line in report.splitlines():
        m = re.match(r"\s*(-?\d+(?:\.\d+)?)\s+([A-Z0-9_]+)\s+(.*)", line)
        if m and float(m.group(1)) != 0:
            rules.append(f"{float(m.group(1)):+5.1f} {m.group(2)}  {m.group(3).strip()}")
    return rules


def find_spamc_command() -> list[str] | None:
    """Return the argv that runs spamc: on PATH, else inside a running 'spamd' Docker container."""
    spamc = shutil.which("spamc")
    if spamc:
        return [spamc]
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, binary found by shutil.which
            [docker, "inspect", "-f", "{{.State.Running}}", SPAMD_CONTAINER],
            capture_output=True,
            timeout=DOCKER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout.strip() == b"true":
        return [docker, "exec", "-i", SPAMD_CONTAINER, "spamc"]
    return None


def run_spamc(raw: bytes, spamc_cmd: list[str]) -> tuple[CheckResult, list[str]]:
    """Score *raw* with the local SpamAssassin daemon through spamc."""
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv from find_spamc_command
            [*spamc_cmd, "-R"], input=raw, capture_output=True, timeout=SPAMC_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return CheckResult("SpamAssassin", Status.SKIP, f"spamc failed: {e}"), []
    out = proc.stdout.decode(errors="replace")
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)", out)
    # spamc prints "0/0" when it cannot reach spamd.
    if not m or float(m.group(2)) == 0:
        return CheckResult("SpamAssassin", Status.SKIP, "spamc gave no score: is spamd running?"), []
    return _score_result("local spamd", float(m.group(1)), float(m.group(2))), _fired_rules(out)


def run_postmark(raw: bytes) -> tuple[CheckResult, list[str]]:
    """Score *raw* with Postmark's hosted SpamAssassin (sends the message to Postmark)."""
    try:
        response = requests.post(
            POSTMARK_SPAMCHECK_URL,
            json={"email": raw.decode(errors="replace"), "options": "long"},
            headers={"Accept": "application/json"},
            timeout=REMOTE_TIMEOUT_SECONDS,
        )
        content: dict[str, Any] = response.json()
    except (requests.RequestException, ValueError) as e:
        return CheckResult("SpamAssassin", Status.SKIP, f"Postmark spamcheck unavailable: {e}"), []
    if response.status_code != 200 or not content.get("success"):
        return CheckResult("SpamAssassin", Status.SKIP, f"Postmark error: {content.get('message', 'unknown')}"), []
    score = float(content.get("score", 0))
    report = str(content.get("report", ""))
    return _score_result("Postmark", score, SPAMASSASSIN_DEFAULT_THRESHOLD), _fired_rules(report)


def run_spamassassin(msg: Message, allow_remote: bool) -> tuple[CheckResult, list[str]]:
    """Use local spamc (on PATH or in the spamd container), else Postmark when allowed, else skip."""
    raw = msg.as_bytes()
    spamc_cmd = find_spamc_command()
    if spamc_cmd:
        return run_spamc(raw, spamc_cmd)
    if allow_remote:
        return run_postmark(raw)
    return (
        CheckResult(
            "SpamAssassin",
            Status.SKIP,
            f"spamc not found and no running '{SPAMD_CONTAINER}' Docker container: start it, or add --spam-remote",
        ),
        [],
    )


# ------------------------------------------------------------------------- entry


def run_spam_check(msg: Message, options: SpamCheckOptions) -> SpamReport:
    """Run every check on *msg* and return the report."""
    report = SpamReport()
    if options.check_dns:
        report.results += run_dns_checks(options)
    report.results += check_headers(msg)
    report.results += check_content(msg)
    sa_result, rules = run_spamassassin(msg, options.allow_remote)
    report.results.append(sa_result)
    report.spamassassin_rules = rules
    return report
