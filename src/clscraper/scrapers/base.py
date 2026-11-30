"""Generic ISP address-lookup + Broadband Facts harvester (Playwright, sync API).

How a lookup works (BaseISPScraper.run):
  1. open the ISP's address / availability page
  2. close cookie banners & pop-ups
  3. type the address (street + unit + ZIP, or one line), pick the autocomplete suggestion, submit
  4. wait until the plans page shows up (or an "unavailable"/"verify address"/bot-check page)
  5. harvest text from the page, hidden HTML, iframes, shadow DOM and JSON network responses
  6. click every "Broadband Facts" / "label" toggle and open label links, harvesting again
  7. regex out the Unique Plan Identifiers (see upi.py)
  8. optional manual assist: you finish the steps in the browser, press Enter, it harvests again

Each ISP subclass mostly just overrides `start_url` and selector lists. Sites change
often: use `playwright codegen <url>` to record the right selectors (see README).
"""
from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Locator, Page
from playwright.sync_api import TimeoutError as PWTimeout

from ..label_parser import FIELDS as LABEL_FIELDS
from ..label_parser import enrich_upis as _enrich_upis
from ..upi import find_upis_in_many

def enrich_upis(upis, chunks):
    """Add label fields; if parsing fails, keep the plan IDs anyway."""
    try:
        return _enrich_upis(upis, chunks)
    except Exception:  # noqa: BLE001
        return upis


# Collects visible text plus text inside open shadow roots (web components).
DEEP_TEXT_JS = """
() => {
  const parts = [document.body ? document.body.innerText : ''];
  const visit = (root) => {
    root.querySelectorAll('*').forEach(el => {
      if (el.shadowRoot) { parts.push(el.shadowRoot.textContent || ''); visit(el.shadowRoot); }
    });
  };
  visit(document);
  return parts.join('\\n');
}
"""


@dataclass
class Address:
    line1: str
    city: str = ""
    state: str = ""
    zip: str = ""
    unit: str = ""
    location_id: str = ""

    def unit_label(self) -> str:
        """'17' -> 'Apt 17'; keeps 'Unit 4B', 'Ste 200', '#5' as typed."""
        u = (self.unit or "").strip()
        return f"Apt {u}" if u and re.fullmatch(r"[A-Za-z]?\d+[A-Za-z]?|[A-Za-z]", u) else u

    def street(self) -> str:
        return f"{self.line1} {self.unit_label()}".strip() if self.unit else self.line1

    def one_line(self, include_unit: bool = True) -> str:
        street = self.street() if include_unit else self.line1
        tail = f"{self.state} {self.zip}".strip()
        return ", ".join(p for p in (street, self.city, tail) if p)

    @classmethod
    def parse(cls, text: str, location_id: str = "") -> "Address":
        """Parse '123 Main St Apt 4, Durham, NC 27701' (best effort)."""
        parts = [p.strip() for p in text.split(",") if p.strip()]
        line1 = parts[0] if parts else text
        unit = ""
        m = re.search(r"\s+((?:apt|unit|ste|suite|#)\s*\S+)$", line1, re.I)
        if m:
            unit, line1 = m.group(1), line1[: m.start()]
        city = state = zip_ = ""
        if len(parts) >= 2:
            m = re.search(r"\b([A-Za-z]{2})\b\s*(\d{5})?(?:-\d{4})?\s*$", parts[-1])
            if m:
                state, zip_ = m.group(1).upper(), m.group(2) or ""
                city = parts[-2] if len(parts) >= 3 else parts[-1][: m.start()].strip()
            else:
                city = parts[1]
        return cls(line1=line1, city=city, state=state, zip=zip_, unit=unit, location_id=location_id)


@dataclass
class ScrapeResult:
    isp: str
    address: str
    location_id: str = ""
    status: str = "pending"   # ok | no_upi_found | not_serviceable | address_issue | blocked | timeout | error
    upis: list[dict] = field(default_factory=list)
    final_url: str = ""
    message: str = ""
    screenshot: str = ""
    html: str = ""
    scraped_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def rows(self, extra: dict | None = None) -> list[dict]:
        """Flatten to one CSV row per UPI (or one row with an empty UPI)."""
        base = {k: v for k, v in asdict(self).items() if k != "upis"}
        base.update(extra or {})
        expected_frns = set(filter(None, str(base.get("nbm_frns", "")).split(";")))
        hits = self.upis or [{}]
        out = []
        for h in hits:
            row = dict(base)
            row.update({
                "upi": h.get("upi", ""), "frn": h.get("frn", ""), "plan_code": h.get("plan_code", ""),
                "upi_source": h.get("source", ""), "context": h.get("context", ""),
            })
            for f in LABEL_FIELDS:
                row[f] = h.get(f, "")
            row["frn_matches_nbm"] = (h.get("frn") in expected_frns) if (h and expected_frns) else ""
            out.append(row)
        return out


def _same_site(a: str, b: str) -> bool:
    from urllib.parse import urlparse
    host = lambda u: ".".join(urlparse(u).netloc.lower().split(".")[-2:])  # noqa: E731
    return host(a) == host(b)


class BaseISPScraper:
    key = "base"
    name = "Generic ISP"
    start_url = ""
    assisted_only = False      # True: no tuned automation, only works in assisted mode

    # Buttons/links that reveal the address form when it is not on the page yet
    open_form_selectors = [
        'button:has-text("Check availability")', 'a:has-text("Check availability")',
        'button:has-text("Check Availability")', 'a:has-text("Check Availability")',
        'button:has-text("Shop now")', 'a:has-text("See plans")', 'button:has-text("See plans")',
        'text=/enter (your )?address/i',
    ]
    address_input_selectors = [
        'input[autocomplete="address-line1"]', 'input[autocomplete*="street" i]',
        'input[name*="street" i]', 'input[id*="street" i]',
        'input[name="address"]', 'input[name="address1"]', 'input[id="address1"]',
        'input[placeholder*="street" i]', 'input[placeholder*="address" i]',
        'input[aria-label*="address" i]', 'input[name*="address" i]', 'input[id*="address" i]',
    ]
    unit_input_selectors = [
        'input[autocomplete="address-line2"]', 'input[name*="apt" i]', 'input[name*="unit" i]',
        'input[placeholder*="apt" i]', 'input[placeholder*="unit" i]', 'input[aria-label*="apt" i]',
        'input[name="address2"]', 'input[id="address2"]',
    ]
    zip_input_selectors = [
        'input[autocomplete="postal-code"]', 'input[name*="zip" i]', 'input[id*="zip" i]',
        'input[placeholder*="zip" i]', 'input[aria-label*="zip" i]',
    ]
    suggestion_selectors = [
        '[role="listbox"] [role="option"]', 'ul[role="listbox"] li', '.pac-item',
        '[class*="suggestion" i] li', '[class*="autocomplete" i] li', '[id*="suggestion" i] li',
        '[class*="typeahead" i] li', '[data-testid*="suggestion" i]',
    ]
    submit_selectors = [
        'button[type="submit"]:visible', 'button:has-text("Check availability")',
        'button:has-text("Check Availability")', 'button:has-text("Find offers")',
        'button:has-text("See offers")', 'button:has-text("Continue")', 'button:has-text("Submit")',
        'button:has-text("Go")',
    ]
    popup_close_selectors = [
        '#onetrust-accept-btn-handler', 'button:has-text("Accept All")', 'button:has-text("Accept all")',
        'button:has-text("Got it")', 'button:has-text("No thanks")', 'button:has-text("No, thanks")',
        '[aria-label="Close"]:visible', '[aria-label="close"]:visible', 'button.close:visible',
    ]
    # Opt-in per ISP (they changed AT&T's working flow when on for everyone):
    unit_after_suggestion = False      # True: type street without unit, fill the unit box that appears after
    text_pick_suggestion = False       # True: click a visible '3147 Broadway ...' suggestion by its text
    keyboard_pick_suggestion = False   # True: press ArrowDown+Enter when no suggestion element is found
    label_link_patterns = [
        r"broadband\s*facts", r"broadband\s*(consumer\s*)?labels?", r"view\s*(the\s*)?labels?",
        r"plan\s*labels?", r"label\s*details",
    ]
    results_ready_patterns = [r"broadband\s*facts", r"\$\s?\d+(\.\d\d)?\s*/\s*mo", r"\bmbps\b", r"\bgig\b"]
    not_serviceable_patterns = [
        r"not available at (this|your) address", r"isn.t available (at|in)", r"no service(s)? available",
        r"outside (of )?our service area", r"we don.t (currently )?(offer|service)",
        r"appears to be a business address",
    ]
    address_issue_patterns = [
        r"we couldn.t find (that|your|this) address", r"(please )?verify your address",
        r"address (was )?not found", r"did you mean", r"select your address", r"choose your address",
    ]
    call_to_order_patterns = [r"please call us to learn more", r"call (us )?to (order|get connected)"]
    blocked_patterns = [
        r"access denied", r"are you a (human|robot)", r"verify you are (a )?human",
        r"unusual (traffic|activity)", r"press (and|&) hold", r"request (was )?blocked",
    ]

    def __init__(self, page: Page, *, timeout_ms: int = 45000, artifacts_dir: str | Path | None = None,
                 manual_assist: bool = False, max_label_clicks: int = 25, log=print):
        self.page = page
        self.timeout_ms = timeout_ms
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir else None
        self.manual_assist = manual_assist
        self.max_label_clicks = max_label_clicks
        self.log = log
        self._responses = []
        self._rejected: list[str] = []     # API calls refused by the site's bot protection
        page.set_default_timeout(timeout_ms)
        page.on("response", self._on_response)
        page.on("requestfinished", self._on_finished)

    # ------------------------------------------------------------------ helpers
    def _on_response(self, resp) -> None:
        try:
            if resp.status in (403, 418, 429) and resp.request.resource_type in ("xhr", "fetch"):
                self._rejected.append(f"{resp.status} {resp.url.split('?')[0][-70:]}")
        except Exception:
            pass

    def _on_finished(self, req) -> None:
        """Keep data responses whose body has FULLY arrived (a stream never finishes, so it is never
        read: reading an endless stream blocked for 50 min on T-Mobile). ISP's own site only."""
        try:
            if req.resource_type not in ("xhr", "fetch", "document"):
                return
            if not _same_site(req.url, self.start_url or req.url):
                return
            self._responses.append(req)
            del self._responses[:-150]
        except Exception:
            pass

    @staticmethod
    def _body(req) -> str:
        resp = req.response()
        if resp is None:
            return ""
        ctype = (resp.headers or {}).get("content-type", "")
        if "event-stream" in ctype or not any(t in ctype for t in ("json", "text", "html")):
            return ""
        return resp.text()

    def first_visible(self, selectors: list[str], timeout_ms: int = 2500) -> Locator | None:
        """Return the first selector that is visible within timeout_ms (checked round-robin)."""
        deadline = time.time() + timeout_ms / 1000
        while True:
            for sel in selectors:
                try:
                    loc = self.page.locator(sel).first
                    if loc.count() and loc.is_visible():
                        return loc
                except Exception:
                    continue
            if time.time() >= deadline:
                return None
            self.page.wait_for_timeout(250)

    def body_text(self) -> str:
        try:
            return self.page.evaluate(DEEP_TEXT_JS) or ""
        except Exception:
            try:
                return self.page.inner_text("body")
            except Exception:
                return ""

    def _new_text(self, text: str) -> str:
        baseline = getattr(self, "_baseline", set())
        return "\n".join(line for line in text.splitlines() if line not in baseline)

    @staticmethod
    def _matches(patterns: list[str], text: str) -> bool:
        return any(re.search(p, text, re.I) for p in patterns)

    # ------------------------------------------------------------------ steps
    def open_start_page(self) -> None:
        self.page.goto(self.start_url, wait_until="domcontentloaded")
        try:
            self.page.wait_for_load_state("networkidle", timeout=10000)
        except PWTimeout:
            pass

    def dismiss_popups(self) -> None:
        for sel in self.popup_close_selectors:
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=1500)
                    self.page.wait_for_timeout(300)
            except Exception:
                continue

    def enter_address(self, addr: Address) -> None:
        field_ = self.first_visible(self.address_input_selectors, 3000)
        if field_ is None:  # address form hidden behind a "Check availability" button?
            opener = self.first_visible(self.open_form_selectors, 3000)
            if opener is None:
                raise RuntimeError("address input not found (update address_input_selectors)")
            opener.click()
            field_ = self.first_visible(self.address_input_selectors, 8000)
            if field_ is None:
                raise RuntimeError("address input not found after opening the form")

        self._baseline = set(self.body_text().splitlines())   # to ignore landing-page marketing text later

        # Separate Apt / ZIP boxes only count if they are *different* elements from the street box
        # (many sites use one box labelled "Street address and apartment").
        zip_field = self._other_field(self.zip_input_selectors, field_)
        unit_field = self._other_field(self.unit_input_selectors, field_) if addr.unit else None
        separate_zip = zip_field is not None and bool(addr.zip)
        unit_later = bool(addr.unit) and unit_field is None and self.unit_after_suggestion
        include_unit = unit_field is None and not unit_later
        if separate_zip:
            text = addr.street() if include_unit else addr.line1
        else:
            text = addr.one_line(include_unit=include_unit)
        field_.click()
        field_.fill("")
        field_.type(text, delay=60)          # typing (not fill) triggers the autocomplete
        self.page.wait_for_timeout(1500)
        self.pick_suggestion(addr)

        if unit_field is not None:
            unit_field.fill(addr.unit)
        elif unit_later:
            self._fill_unit_after_suggestion(addr, field_)
        if separate_zip:
            zip_field.fill(addr.zip)
        self.submit(near=field_)

    def _fill_unit_after_suggestion(self, addr: Address, main: Locator, timeout_ms: int = 5000) -> bool:
        """Some sites (Verizon) ask for the apartment only after the street address is picked."""
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            field_ = self._other_field(self.unit_input_selectors, main)
            if field_ is not None:
                try:
                    if field_.evaluate("e => e.tagName") == "SELECT":
                        labels = field_.locator("option").all_inner_texts()
                        hit = next((t for t in labels if re.search(rf"\b{re.escape(addr.unit)}\b", t)), None)
                        if hit:
                            field_.select_option(label=hit)
                            return True
                        return False
                    field_.click()
                    field_.fill("")
                    field_.type(addr.unit, delay=60)
                    self.page.wait_for_timeout(1200)
                    opt = self.page.get_by_role("option").filter(has_text=re.compile(rf"\b{re.escape(addr.unit)}\b"))
                    if opt.count() and opt.first.is_visible():
                        opt.first.click()
                    return True
                except Exception:
                    return False
            self.page.wait_for_timeout(300)
        return False

    def _other_field(self, selectors: list[str], main: Locator) -> Locator | None:
        """First visible field matching *selectors* that is not the *main* element."""
        for sel in selectors:
            try:
                loc = self.page.locator(sel)
                for i in range(min(loc.count(), 5)):
                    el = loc.nth(i)
                    if el.is_visible() and not el.evaluate("(a, b) => a === b", main.element_handle()):
                        return el
            except Exception:
                continue
        return None

    def pick_suggestion(self, addr: Address) -> bool:
        sug = self.first_visible(self.suggestion_selectors, 3000)
        if sug is None:
            # Custom dropdowns (e.g. Verizon, inside shadow DOM) don't use listbox/option roles:
            # find a visible suggestion by its text, else select the first one with the keyboard.
            if self.text_pick_suggestion and self._pick_suggestion_by_text(addr):
                return True
            if self.keyboard_pick_suggestion:
                self.page.keyboard.press("ArrowDown")
                self.page.wait_for_timeout(300)
                self.page.keyboard.press("Enter")
                self.page.wait_for_timeout(800)
                return True
            return False
        # Prefer the suggestion that contains the house number and the ZIP (or city)
        house = addr.line1.split()[0] if addr.line1 else ""
        for sel in self.suggestion_selectors:
            try:
                opts = self.page.locator(sel)
                if not (opts.count() and opts.first.is_visible()):
                    continue
                best, best_score = None, 0
                for i in range(min(opts.count(), 10)):
                    t = opts.nth(i).inner_text()
                    if not house or not re.search(rf"\b{re.escape(house)}\b", t):
                        continue
                    score = (1 + 4 * bool(addr.zip and addr.zip in t)
                             + 2 * bool(addr.unit and re.search(rf"\b{re.escape(addr.unit)}\b", t))
                             + bool(addr.city and addr.city.lower() in t.lower()))
                    if score > best_score:
                        best, best_score = opts.nth(i), score
                if best is not None:
                    best.click()
                    return True
                break
            except Exception:
                continue
        sug.click()
        return True

    def _pick_suggestion_by_text(self, addr: Address, timeout_ms: int = 4000) -> bool:
        """Click a short visible element reading like '3147 Broadway ...' (not the input itself)."""
        words = addr.line1.split()
        if len(words) < 2:
            return False
        pat = re.compile(rf"\b{re.escape(words[0])}\s+{re.escape(words[1])}", re.I)
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            best, best_score = None, -1
            loc = self.page.get_by_text(pat)          # pierces open shadow DOM
            try:
                n = min(loc.count(), 20)
            except Exception:
                n = 0
            for i in range(n):
                el = loc.nth(i)
                try:
                    if not el.is_visible() or el.evaluate("e => ['INPUT','TEXTAREA'].includes(e.tagName)"):
                        continue
                    t = el.inner_text().strip()
                    if not t or len(t) > 160 or t in getattr(self, "_baseline", set()):
                        continue
                    low = t.lower()
                    score = (2 * bool(addr.zip and addr.zip in t)
                             + 2 * bool(addr.unit and re.search(rf"\b{re.escape(addr.unit)}\b", t))
                             + bool(addr.city and addr.city.lower() in low))
                    if score > best_score:
                        best, best_score = el, score
                except Exception:
                    continue
            if best is not None:
                try:
                    best.click(timeout=3000)
                    self.page.wait_for_timeout(800)
                    return True
                except Exception:
                    pass
            self.page.wait_for_timeout(400)
        return False

    def submit(self, near: Locator | None = None) -> None:
        # 1) ISP-specific / generic submit selectors, 2) a button in the same form or block as the
        # address box (avoids clicking an unrelated button elsewhere on the page), 3) Enter.
        btn = self.first_visible(self.submit_selectors, 1500)
        if btn is None and near is not None:
            for xp in ("xpath=ancestor::form[1]//button[not(@disabled)]",
                       "xpath=ancestor::*[.//button][1]//button[not(@disabled)]"):
                try:
                    cand = near.locator(xp).first
                    if cand.count() and cand.is_visible():
                        btn = cand
                        break
                except Exception:
                    continue
        if btn is not None:
            try:
                btn.click(timeout=5000)
                return
            except Exception:
                pass
        self.page.keyboard.press("Enter")

    def wait_for_results(self) -> str:
        """Poll the page until it looks like results / an error page. Returns the body text."""
        start_url = self.page.url
        deadline = time.time() + self.timeout_ms / 1000
        text = ""
        while time.time() < deadline:
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=5000)
            except PWTimeout:
                pass
            text = self.body_text()
            new = self._new_text(text)
            if (self._matches(self.blocked_patterns, text)
                    or self._matches(self.not_serviceable_patterns, new)
                    or self._matches(self.address_issue_patterns, new)
                    or (self._matches(self.results_ready_patterns, text) and self.page.url != start_url)):
                break
            self.page.wait_for_timeout(1000)
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        return self.body_text() or text

    def handle_address_issue(self, addr: Address) -> bool:
        """'Did you mean...?' pages: pick the closest suggested address and continue."""
        picked = self.pick_suggestion(addr)
        if not picked:
            radio = self.first_visible(['input[type="radio"]', '[role="radio"]'], 1500)
            if radio is None:
                return False
            radio.click()
        self.submit()
        self.wait_for_results()
        return True

    # URL fragments that mean "we don't serve this address" (e.g. Xfinity's partner-out-of-footprint page)
    not_serviceable_url_patterns = [r"out-of-footprint", r"not-?serviceable", r"no-?service"]

    def classify(self, text: str) -> str:
        try:
            if self._matches(self.not_serviceable_url_patterns, self.page.url):
                return "not_serviceable"
        except Exception:
            pass
        if self._matches(self.blocked_patterns, text):
            return "blocked"
        # Only judge on text that appeared after the address was submitted, so marketing copy
        # like "not available in all areas" on the landing page is not mistaken for a verdict.
        text = self._new_text(text)
        if self._matches(self.call_to_order_patterns, text):
            return "call_to_order"
        if self._matches(self.not_serviceable_patterns, text):
            return "not_serviceable"
        if self._matches(self.address_issue_patterns, text):
            return "address_issue"
        return "loaded"

    def harvest(self, include_network: bool = True) -> list[tuple[str, str]]:
        chunks: list[tuple[str, str]] = [("dom_text", self.body_text())]
        try:   # all text incl. collapsed/hidden labels (T-Mobile), without scripts and styles
            chunks.append(("dom_all_text", self.page.evaluate(
                "() => { const b = document.body.cloneNode(true);"
                " b.querySelectorAll('script,style,noscript,template').forEach(e => e.remove());"
                " return b.textContent.replace(/[ \\t]+/g, ' '); }")))
        except Exception:
            pass
        try:
            chunks.append(("html", self.page.content()))
        except Exception:
            pass
        for fr in self.page.frames[1:]:
            try:
                chunks.append((f"iframe:{fr.url[:80]}", fr.content()))
            except Exception:
                continue
        if include_network:
            for resp in list(self._responses):
                try:
                    body = self._body(resp)
                    if body and len(body) < 5_000_000:
                        chunks.append((f"network:{resp.url[:120]}", body))
                except Exception:
                    continue
        return chunks

    def open_labels(self) -> list[tuple[str, str]]:
        """Click label toggles (harvesting each modal) and visit label links."""
        chunks: list[tuple[str, str]] = []
        hrefs: list[str] = []
        clicks = 0
        here = self.page.url.split("#")[0]
        for pat in self.label_link_patterns:
            loc = self.page.get_by_text(re.compile(pat, re.I))
            try:
                n = loc.count()
            except Exception:
                continue
            for i in range(n):
                if clicks >= self.max_label_clicks:
                    break
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    href = el.evaluate("e => { const a = e.closest('a'); return a ? a.href : ''; }") or ""
                    if href and not _same_site(href, here):
                        continue            # e.g. fcc.gov/broadbandlabels printed on every label
                    if href and not href.startswith("javascript") and href.split("#")[0] != here:
                        if href not in hrefs:
                            hrefs.append(href)
                        continue
                    el.scroll_into_view_if_needed(timeout=2000)
                    el.click(timeout=3000)
                    clicks += 1
                    self.page.wait_for_timeout(1200)
                    chunks += self.harvest(include_network=False)
                    if self.page.url.split("#")[0] != here:   # click navigated away
                        self.page.go_back()
                        self.page.wait_for_timeout(1500)
                    else:
                        self.page.keyboard.press("Escape")
                except Exception:
                    continue
        for href in hrefs[: self.max_label_clicks]:
            p = self.page.context.new_page()
            try:
                p.goto(href, wait_until="domcontentloaded", timeout=self.timeout_ms)
                try:
                    p.wait_for_load_state("networkidle", timeout=8000)
                except PWTimeout:
                    pass
                chunks.append((f"label_page:{href[:120]}", p.content()))
                chunks.append((f"label_page_text:{href[:120]}", p.inner_text("body")))
            except Exception:
                pass
            finally:
                p.close()
        return chunks

    def save_artifacts(self, res: ScrapeResult, addr: Address) -> None:
        if not self.artifacts_dir:
            return
        d = self.artifacts_dir / self.key
        d.mkdir(parents=True, exist_ok=True)
        slug = addr.location_id or re.sub(r"[^A-Za-z0-9]+", "_", addr.one_line())[:60]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            png = d / f"{slug}_{stamp}.png"
            self.page.screenshot(path=str(png), full_page=True)
            res.screenshot = str(png)
            html = d / f"{slug}_{stamp}.html"
            html.write_text(self.page.content())
            res.html = str(html)
        except Exception:
            pass

    # ------------------------------------------------------------------ assisted mode
    def assist(self, addr: Address, max_minutes: float = 10, on_update=None) -> ScrapeResult:
        """Human-in-the-loop lookup for sites whose bot protection blocks automation.

        Opens the ISP page and pre-fills the address. YOU pick the suggestion, open the plans and
        click each 'Broadband Facts'. Every few seconds the scraper reads all open tabs and the
        site's background responses. Close the browser window (or all its tabs) when done.
        """
        res = ScrapeResult(isp=self.key, address=addr.one_line(), location_id=addr.location_id)
        ctx = self.page.context
        chunks: list[tuple[str, str]] = []
        seen: set[int] = set()

        def watch(p):
            p.on("response", self._on_response)
            p.on("requestfinished", self._on_finished)
        ctx.on("page", watch)

        try:
            self.open_start_page()
            self.dismiss_popups()
            field_ = self.first_visible(self.address_input_selectors, 4000)
            if field_ is not None:          # pre-fill only; the human picks from the dropdown
                field_.click()
                field_.fill("")
                field_.type(addr.one_line(include_unit=not self.unit_after_suggestion), delay=40)
        except Exception as e:  # noqa: BLE001 - the human can still type it
            res.message = f"pre-fill failed: {type(e).__name__}"

        deadline = time.time() + max_minutes * 60
        n_found = 0
        while time.time() < deadline:
            pages = [p for p in ctx.pages if not p.is_closed()]
            if not pages:
                break
            for p in pages:
                try:
                    chunks.append(("dom_text", p.evaluate(DEEP_TEXT_JS) or ""))
                    chunks.append(("html", p.content()))
                    res.final_url = p.url
                except Exception:
                    continue
            for resp in list(self._responses):           # read bodies before the page goes away
                if id(resp) in seen:
                    continue
                seen.add(id(resp))
                try:
                    body = self._body(resp)
                    if body and len(body) < 5_000_000:
                        chunks.append((f"network:{resp.url[:120]}", body))
                except Exception:
                    pass
            chunks = chunks[-400:]                        # keep memory bounded
            upis = find_upis_in_many(chunks)
            if len(upis) != n_found:
                n_found = len(upis)
                res.upis = enrich_upis(upis, chunks)
                if on_update:
                    on_update(res)
            try:
                pages[0].wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)

        res.upis = enrich_upis(find_upis_in_many(chunks), chunks) or res.upis
        res.status = "ok" if res.upis else (
            "not_serviceable" if self._matches(self.not_serviceable_url_patterns, res.final_url or "") else "no_upi_found")
        res.message = (res.message + " | assisted").strip(" |")
        return res

    # ------------------------------------------------------------------ main
    def run(self, addr: Address) -> ScrapeResult:
        res = ScrapeResult(isp=self.key, address=addr.one_line(), location_id=addr.location_id)
        chunks: list[tuple[str, str]] = []
        state = "error"
        try:
            self.open_start_page()
            self.dismiss_popups()
            self.enter_address(addr)
            text = self.wait_for_results()
            state = self.classify(text)
            if state == "address_issue" and self.handle_address_issue(addr):
                state = self.classify(self.body_text())
            self.dismiss_popups()
            if state != "blocked":
                chunks += self.harvest()
                # Labels already in the page (often hidden in collapsed cards, e.g. T-Mobile)?
                # Then don't click through every label: that only costs time.
                if not find_upis_in_many(chunks):
                    chunks += self.open_labels()
        except PWTimeout as e:
            state, res.message = "timeout", str(e)[:300]
        except Exception as e:  # noqa: BLE001 - record and move on
            state, res.message = "error", f"{type(e).__name__}: {e}"[:300]

        res.upis = find_upis_in_many(chunks)
        if not res.upis and self.manual_assist:
            self.log(f"\n[{self.name}] Automatic lookup ended with status '{state}'.\n"
                     f"  In the browser window: finish entering {addr.one_line()!r}, open the plans\n"
                     f"  and expand the Broadband Facts labels. Then press Enter here (or type 'skip').")
            if input("> ").strip().lower() != "skip":
                chunks = self.harvest() + self.open_labels()
                res.upis = find_upis_in_many(chunks)
                if res.upis:
                    res.message = (res.message + " | manual assist").strip(" |")
                state = self.classify(self.body_text()) if not res.upis else state

        # Plans shown on the page win; ids only seen in background data (e.g. a JSON list of ALL the
        # ISP's plans, as on T-Mobile) are used only when the page itself shows none.
        on_page = [h for h in res.upis if not str(h.get("source", "")).startswith("network:")]
        if on_page:
            res.upis = on_page
        res.upis = enrich_upis(res.upis, chunks)
        res.status = "ok" if res.upis else ("no_upi_found" if state == "loaded" else state)
        if not res.upis and self._rejected and res.status in ("no_upi_found", "address_issue", "error"):
            res.status = "blocked"
            res.message = ("The site's bot protection refused the lookup (" + ", ".join(self._rejected[:3])
                           + ").")
        try:
            res.final_url = self.page.url
        except Exception:
            pass
        self.save_artifacts(res, addr)
        return res
