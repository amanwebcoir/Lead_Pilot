import json
import ipaddress
import logging
import os
import random
import re
import socket
import threading
import time
from typing import Callable
from urllib.parse import urljoin, urlparse
import requests
import urllib3
from bs4 import BeautifulSoup
from requests.structures import CaseInsensitiveDict

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?\d[\d ()-]{7,}\d)")
ASSET_EXT_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|css|js|woff2?|ttf|eot)$", re.IGNORECASE)
IGNORED_EMAIL_RE = re.compile(r"(sentry|wixpress|example\.com|yourdomain|email\.com|domain\.com|noreply|no-reply)", re.IGNORECASE)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LeadPilot/1.0)"}
SERPER_MAPS_URL = "https://google.serper.dev/maps"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
_MAX_WEBSITE_REDIRECTS = 5
_MAX_WEBSITE_RESPONSE_BYTES = 2 * 1024 * 1024

_ai_throttle_lock = threading.Lock()
_next_ai_time = 0.0
_AI_MIN_GAP_SEC = 1.2
logger = logging.getLogger(__name__)


def get_model() -> str:
    return (os.getenv("GROQ_MODEL") or DEFAULT_GROQ_MODEL).strip()


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url) and not re.match(r"^[a-zA-Z0-9.-]+:\d+(/|$)", url):
            return ""
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return url


def _website_timeout() -> urllib3.Timeout:
    return urllib3.Timeout(connect=3.0, read=8.0)


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _resolve_public_addresses(host: str, port: int) -> list[str]:
    try:
        ascii_host = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ValueError("Website hostname is invalid.") from exc

    if (
        not ascii_host
        or ascii_host == "localhost"
        or ascii_host.endswith((".localhost", ".local", ".internal", ".test", ".invalid"))
    ):
        raise ValueError("Website hostname is not publicly routable.")

    try:
        literal = ipaddress.ip_address(ascii_host)
    except ValueError:
        try:
            results = socket.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError("Website DNS lookup failed.") from exc
        addresses = {result[4][0].split("%", 1)[0] for result in results}
    else:
        addresses = {str(literal)}

    if not addresses:
        raise ValueError("Website hostname did not resolve to an IP address.")

    for value in addresses:
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("Website resolved to an invalid IP address.") from exc
        if not _is_public_ip(address):
            raise ValueError("Website resolves to a non-public IP address.")
    return sorted(addresses)


def _safe_get(url: str) -> requests.Response:
    """Fetch a public website while validating and pinning every redirect destination."""
    current_url = url

    for redirect_count in range(_MAX_WEBSITE_REDIRECTS + 1):
        parsed = urlparse(current_url)
        scheme = parsed.scheme.lower()
        if (
            scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("Website URL must use HTTP or HTTPS without embedded credentials.")

        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise ValueError("Website URL contains an invalid port.") from exc
        if not 1 <= port <= 65535:
            raise ValueError("Website URL contains an invalid port.")

        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        addresses = _resolve_public_addresses(host, port)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        authority_host = f"[{host}]" if ":" in host else host
        host_header = authority_host
        if port != (443 if scheme == "https" else 80):
            host_header += f":{port}"

        raw_response = None
        pool = None
        last_error = None
        for address in addresses:
            pool_type = urllib3.HTTPSConnectionPool if scheme == "https" else urllib3.HTTPConnectionPool
            pool_options = {
                "timeout": _website_timeout(),
                "retries": False,
            }
            if scheme == "https":
                pool_options.update(
                    server_hostname=host,
                    assert_hostname=host,
                    cert_reqs="CERT_REQUIRED",
                )
            pool = pool_type(address, port, **pool_options)
            try:
                raw_response = pool.request(
                    "GET",
                    target,
                    headers={**HEADERS, "Host": host_header},
                    timeout=_website_timeout(),
                    retries=False,
                    redirect=False,
                    preload_content=False,
                )
                break
            except (urllib3.exceptions.HTTPError, OSError) as exc:
                pool.close()
                pool = None
                last_error = exc

        if raw_response is None:
            if last_error is not None:
                raise last_error
            raise requests.RequestException("Could not connect to the public website.")

        try:
            location = raw_response.headers.get("Location")
            if raw_response.status in (301, 302, 303, 307, 308) and location:
                if redirect_count == _MAX_WEBSITE_REDIRECTS:
                    raise requests.TooManyRedirects("Website exceeded the redirect limit.")
                current_url = urljoin(current_url, location)
                continue

            content_length = raw_response.headers.get("Content-Length")
            if content_length and int(content_length) > _MAX_WEBSITE_RESPONSE_BYTES:
                raise requests.RequestException("Website response exceeds the size limit.")
            content = raw_response.read(_MAX_WEBSITE_RESPONSE_BYTES + 1, decode_content=True)
            if len(content) > _MAX_WEBSITE_RESPONSE_BYTES:
                raise requests.RequestException("Website response exceeds the size limit.")

            response = requests.Response()
            response.status_code = raw_response.status
            response.headers = CaseInsensitiveDict(raw_response.headers)
            response.url = current_url
            response.reason = raw_response.reason
            response.encoding = requests.utils.get_encoding_from_headers(response.headers)
            response._content = content
            response._content_consumed = True
            return response
        finally:
            raw_response.close()
            if pool is not None:
                pool.close()

    raise requests.TooManyRedirects("Website exceeded the redirect limit.")


def _valid_email(addr: str) -> bool:
    addr = addr.strip().lower()
    if not addr or ASSET_EXT_RE.search(addr) or IGNORED_EMAIL_RE.search(addr):
        return False
    return bool(EMAIL_RE.fullmatch(addr))


def _valid_phone(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    return 7 <= len(digits) <= 15


def _wait_for_ai_slot() -> None:
    """Space out Groq API calls across threads to reduce 429 rate-limit bursts."""
    global _next_ai_time
    with _ai_throttle_lock:
        now = time.monotonic()
        wait = _next_ai_time - now
        if wait > 0:
            time.sleep(wait)
        _next_ai_time = time.monotonic() + _AI_MIN_GAP_SEC


def _push_ai_cooldown(delay: float) -> None:
    """Push shared cooldown forward so concurrent workers back off together on 429."""
    global _next_ai_time
    with _ai_throttle_lock:
        target = time.monotonic() + delay
        if target > _next_ai_time:
            _next_ai_time = target


def _extract_retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if headers:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw:
            try:
                return max(1.0, min(float(raw), 60.0))
            except (TypeError, ValueError):
                pass
    match = re.search(r"try again in\s+([\d.]+)\s*(ms|s|m)", str(exc), re.IGNORECASE)
    if match:
        val = float(match.group(1))
        unit = match.group(2).lower()
        if unit == "ms":
            val /= 1000.0
        elif unit == "m":
            val *= 60.0
        return max(1.0, min(val, 60.0))
    return None


def _is_rate_limit_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    msg = str(exc).lower()
    return "429" in msg or "rate_limit" in msg or "rate limit" in msg or "too many requests" in msg


def _is_transient_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (500, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("timeout", "connection", "temporarily unavailable", "bad gateway", "overloaded"))


def ai(
    prompt: str,
    system: str = "You are a practical B2B growth analyst. Be specific, concise and honest.",
    retries: int = 4,
) -> tuple[bool, str]:
    """
    Call AI with multi-provider fallback. Backward-compatible signature.

    Tries the new multi-provider manager first if any providers/keys are
    configured. Falls back to the direct Groq implementation if the
    manager has no chain available (e.g. no keys added yet in Settings).
    """
    # Try new multi-provider manager
    try:
        from backend.ai.ai_provider import ai_with_fallback, _get_fallback_chain
        chain = _get_fallback_chain("general")
        if chain:
            return ai_with_fallback(prompt=prompt, system=system, task_type="general")
    except Exception as e:
        logger.warning(
            "Multi-provider manager unavailable; attempting configured Groq fallback (%s).",
            type(e).__name__,
        )

    # Legacy direct Groq fallback
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        return False, (
            "No AI providers configured. Add an API key and model in Settings or set "
            "provider API keys/models in .env."
        )
    try:
        from groq import Groq

        client = Groq(api_key=key)
        last_err = ""
        for attempt in range(retries + 1):
            _wait_for_ai_slot()
            try:
                resp = client.chat.completions.create(
                    model=get_model(),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.35,
                )
                content = (resp.choices[0].message.content or "").strip()
                if not content:
                    return False, "AI returned an empty response."
                return True, content
            except Exception as e:
                last_err = str(e).replace(key, "[REDACTED]")
                if _is_rate_limit_error(e) and attempt < retries:
                    retry_after = _extract_retry_after(e)
                    delay = retry_after if retry_after is not None else min(30.0, (2.0 ** (attempt + 1)))
                    delay += random.uniform(0.25, 1.0)
                    _push_ai_cooldown(delay)
                    time.sleep(delay)
                    continue
                if _is_transient_error(e) and attempt < min(2, retries):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
        return False, f"AI request failed: {last_err}"
    except Exception as e:
        return False, f"AI request failed: {str(e).replace(key, '[REDACTED]')}"


def _ai_for_task(prompt: str, system: str, task_type: str) -> tuple[bool, str]:
    """
    Call AI with task-aware routing through the multi-provider manager.
    Falls back to the standard ai() function if the manager has no chain.
    """
    try:
        from backend.ai.ai_provider import ai_with_fallback, _get_fallback_chain
        chain = _get_fallback_chain(task_type)
        if chain:
            return ai_with_fallback(prompt=prompt, system=system, task_type=task_type)
    except Exception as e:
        logger.warning(
            "Task-aware AI provider routing unavailable; using configured fallback (%s).",
            type(e).__name__,
        )
    return ai(prompt, system)


def _ai_for_task_with_model(
    prompt: str,
    system: str,
    task_type: str,
) -> tuple[bool, str, str]:
    """Return the model that actually handled the request, not the first candidate."""
    try:
        from backend.ai.ai_provider import _get_fallback_chain, execute_ai_request

        chain = _get_fallback_chain(task_type)
        request_task = task_type
        if not chain:
            chain = _get_fallback_chain("general")
            request_task = "general"
        if chain:
            result = execute_ai_request(
                prompt=prompt,
                system=system,
                task_type=request_task,
            )
            model = f"{result.provider}/{result.model_id}" if result.success else ""
            return result.success, result.content or result.error_message, model
    except Exception as e:
        logger.warning("AI request failed before provider execution (%s).", type(e).__name__)
        return False, "AI provider configuration or request failed.", ""

    success, response = ai(prompt, system)
    return success, response, get_model() if success else ""


def parse_email_draft(raw: str) -> tuple[str, str]:
    match = re.search(
        r"\*{0,2}SUBJECT\s*:?\*{0,2}\s*:?\s*(.*?)\s*\*{0,2}BODY\s*:?\*{0,2}\s*:?\s*(.*)",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match and ("SUBJECT" in raw.upper() and "BODY" in raw.upper()):
        subject = re.sub(r"^[\s*:]+|[\s*]+$", "", match.group(1))
        body = re.sub(r"^[\s*:]+", "", match.group(2)).strip()
        return subject, body
    body_match = re.search(r"\*{0,2}BODY\s*:\*{0,2}\s*", raw, flags=re.IGNORECASE)
    if body_match:
        subject_part = raw[: body_match.start()]
        subject_part = re.sub(r"^\s*\*{0,2}SUBJECT\s*:\*{0,2}\s*", "", subject_part, flags=re.IGNORECASE)
        return subject_part.strip().strip("*").strip(), raw[body_match.end() :].strip()
    return "", raw.strip()


def build_maps_query(name: str = "", category: str = "", location: str = "") -> str:
    category = (category or "").strip()
    location = (location or "").strip()
    if category and location:
        return f"{category} in {location}"
    if category:
        return category
    if location:
        return location
    return (name or "").strip()


def _parse_place(place: dict) -> dict | None:
    name = (place.get("title") or "").strip()
    if not name:
        return None
    address = (place.get("address") or "").strip()
    phone = (place.get("phoneNumber") or "").strip()
    website = (place.get("website") or "").strip()
    category = (place.get("type") or "").strip()
    if not category:
        types = place.get("types") or []
        category = str(types[0]).strip() if types else ""
    place_id = str(place.get("placeId") or place.get("cid") or "").strip()
    try:
        rating = float(place.get("rating") or 0.0)
    except (TypeError, ValueError):
        rating = 0.0
    try:
        reviews = int(place.get("ratingCount") or 0)
    except (TypeError, ValueError):
        reviews = 0
    return {
        "business_name": name,
        "category": category,
        "phone": phone,
        "website": website,
        "address": address,
        "rating": rating,
        "reviews": reviews,
        "place_id": place_id,
        "source": "google_maps",
    }


def scrape_google_maps(
    query: str,
    limit: int = 20,
    on_page: Callable[[list[dict]], None] | None = None,
) -> list[dict]:
    """Scrape Google Maps places exclusively via Serper Maps API with pagination."""
    key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not key:
        raise ValueError("SERPER_API_KEY missing in .env. Add it and restart the server.")
    query = (query or "").strip()
    if not query:
        raise ValueError("Google Maps search query is required.")

    target = int(limit)
    if target < 1:
        raise ValueError("Lead target must be a positive integer.")
    max_pages = max(1, (target + 19) // 20 + 1)
    headers = {"X-API-KEY": key, "Content-Type": "application/json"}

    seen: set[str] = set()
    collected: list[dict] = []
    ll = ""

    for page_num in range(1, max_pages + 1):
        if len(collected) >= target:
            break
        payload: dict = {"q": query, "page": page_num}
        if ll:
            payload["ll"] = ll

        resp = requests.post(SERPER_MAPS_URL, headers=headers, json=payload, timeout=30)
        if resp.status_code == 401 or resp.status_code == 403:
            raise ValueError("Invalid SERPER_API_KEY or unauthorized Serper Maps API request.")
        resp.raise_for_status()
        data = resp.json()

        if page_num == 1:
            ll = (data.get("ll") or "").strip()

        raw_places = data.get("places") or []
        if not raw_places:
            break

        page_batch: list[dict] = []
        for raw in raw_places:
            item = _parse_place(raw)
            if not item:
                continue
            dedupe_key = (
                f"pid:{item['place_id']}"
                if item["place_id"]
                else f"na:{item['business_name'].lower()}|{item['address'].lower()}"
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            collected.append(item)
            page_batch.append(item)
            if len(collected) >= target:
                break

        if page_batch and on_page:
            on_page(page_batch)

        if not page_batch:
            break
        if page_num == 1 and not ll:
            break

    return collected


def _extract_contacts_from_soup(html: str, soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    emails: list[str] = []
    phones: list[str] = []

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0].strip()
            if _valid_email(addr) and addr not in emails:
                emails.append(addr)
        elif href.lower().startswith("tel:"):
            ph = href[4:].split("?", 1)[0].strip()
            if _valid_phone(ph) and ph not in phones:
                phones.append(ph)

    text = soup.get_text(" ", strip=True)
    for match in EMAIL_RE.findall(text):
        if _valid_email(match) and match not in emails:
            emails.append(match)
    if not emails:
        for match in EMAIL_RE.findall(html):
            if _valid_email(match) and match not in emails:
                emails.append(match)

    for match in PHONE_RE.findall(text):
        cleaned = match.strip()
        if _valid_phone(cleaned) and cleaned not in phones:
            phones.append(cleaned)

    return emails[:10], phones[:10]


def _pick_best_contact_with_ai(
    business_name: str,
    emails: list[str],
    phones: list[str],
) -> tuple[str, str]:
    best_email = emails[0] if emails else ""
    best_phone = phones[0] if phones else ""
    if (len(emails) <= 1 and len(phones) <= 1) or not (os.getenv("GROQ_API_KEY") or "").strip():
        return best_email, best_phone

    ok, reply = ai(
        f'Business: {business_name}\n'
        f'Candidate emails: {json.dumps(emails)}\n'
        f'Candidate phones: {json.dumps(phones)}\n'
        'Pick the single best official contact email and phone STRICTLY from the candidate lists above. '
        'Return ONLY JSON like {"email": "...", "phone": "..."}. Never invent new values.',
        system="You select the cleanest official business contact strictly from provided lists. Output valid JSON only.",
    )
    if not ok:
        return best_email, best_phone
    try:
        m = re.search(r"\{.*?\}", reply, re.DOTALL)
        if m:
            parsed = json.loads(m.group(0))
            cand_e = (parsed.get("email") or "").strip()
            cand_p = (parsed.get("phone") or "").strip()
            if cand_e in emails:
                best_email = cand_e
            if cand_p in phones:
                best_phone = cand_p
    except Exception:
        pass
    return best_email, best_phone


def enrich_site(url: str, business_name: str = "") -> dict:
    """Extract publicly visible email and phone from homepage + contact page, using AI to pick the best match."""
    target = _normalize_url(url)
    if not target:
        return {"email": "", "phone": "", "error": "Invalid or missing website URL."}
    try:
        r = _safe_get(target)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        emails, phones = _extract_contacts_from_soup(r.text, soup)

        if not emails:
            base_host = urlparse(r.url).netloc.lower()
            contact_url = ""
            for a in soup.find_all("a", href=True):
                label = a.get_text(" ", strip=True).lower()
                href = a["href"].strip()
                if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue
                if any(k in label or k in href.lower() for k in ("contact", "about", "reach-us")):
                    candidate = urljoin(r.url, href)
                    if urlparse(candidate).netloc.lower() == base_host:
                        contact_url = candidate
                        break
            if contact_url:
                try:
                    rc = _safe_get(contact_url)
                    if rc.status_code == 200:
                        sc = BeautifulSoup(rc.text, "html.parser")
                        e2, p2 = _extract_contacts_from_soup(rc.text, sc)
                        for e in e2:
                            if e not in emails:
                                emails.append(e)
                        for p in p2:
                            if p not in phones:
                                phones.append(p)
                except Exception:
                    pass

        best_email, best_phone = _pick_best_contact_with_ai(business_name, emails, phones)
        return {"email": best_email, "phone": best_phone, "error": ""}
    except Exception as e:
        return {"email": "", "phone": "", "error": str(e)}


def _parse_structured_report(text: str) -> dict[str, str]:
    """Parse JSON AI intelligence response with clean plain-text fallback."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            def _as_text(val) -> str:
                if isinstance(val, list):
                    return "\n".join(f"- {str(v).strip()}" for v in val if str(v).strip())
                return str(val or "").strip()

            insights = _as_text(data.get("insights"))
            pain_points = _as_text(data.get("pain_points"))
            recommendations = _as_text(data.get("recommendations"))
            outreach = _as_text(data.get("outreach_suggestions"))
            if any((insights, pain_points, recommendations, outreach)):
                return {
                    "insights": insights,
                    "pain_points": pain_points,
                    "recommendations": recommendations,
                    "outreach_suggestions": outreach,
                }
        except Exception:
            pass
    return {
        "insights": text.strip(),
        "pain_points": "",
        "recommendations": "",
        "outreach_suggestions": "",
    }


def audit_site(url: str, business_name: str = "", category: str = "") -> dict:
    """
    Audit a prospect website and produce a single structured AI report
    (insights, pain_points, recommendations, outreach_suggestions) in ONE Groq call.
    """
    target = _normalize_url(url)
    if not target:
        return {
            "ok": False,
            "report": "No valid website supplied. Website audit cannot run.",
            "checks": {},
            "score_base": 0,
            "insights": "",
            "pain_points_text": "",
            "recommendations": "",
            "outreach_suggestions": "",
            "ai_ok": False,
            "ai_error": "",
            "model_used": "",
        }
    try:
        r = _safe_get(target)
        r.raise_for_status()
        s = BeautifulSoup(r.text, "html.parser")

        title = s.title.get_text(" ", strip=True) if s.title else "Missing"
        desc = s.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        viewport = s.find("meta", attrs={"name": re.compile(r"^viewport$", re.I)})
        h1_count = len(s.find_all("h1"))
        is_https = r.url.startswith("https://")
        links = s.find_all("a", href=True)
        imgs = s.find_all("img")
        cta_count = sum(
            1
            for a in links
            if any(k in a.get_text(" ", strip=True).lower() for k in ["contact", "quote", "book", "call", "demo"])
        )
        missing_alt = sum(1 for i in imgs if not (i.get("alt") or "").strip())

        checks = {
            "Page title": title or "Missing",
            "Meta description": "Present" if desc and (desc.get("content") or "").strip() else "Missing",
            "Mobile viewport": "Present" if viewport and (viewport.get("content") or "").strip() else "Missing",
            "H1 headings": h1_count,
            "HTTPS": "Yes" if is_https else "No",
            "CTA indicators": cta_count,
            "Images missing alt": missing_alt,
        }
        facts = "\n".join(f"{k}: {v}" for k, v in checks.items())

        score_base = 20
        if checks["HTTPS"] == "Yes":
            score_base += 15
        if checks["Page title"] != "Missing":
            score_base += 10
        if checks["Meta description"] == "Present":
            score_base += 10
        if checks["Mobile viewport"] == "Present":
            score_base += 10
        if h1_count >= 1:
            score_base += 5
        if cta_count >= 1:
            score_base += 10
        if missing_alt == 0 and len(imgs) > 0:
            score_base += 5

        from backend.ai.groq_client import analyze_lead_intelligence, get_groq_model_name
        from backend.ai.service import consume_structured_usage

        ai_ok, intelligence, ai_text = analyze_lead_intelligence(
            business_name=business_name or target,
            category=category or "Local business",
            website=r.url,
            facts=facts,
        )
        structured_usage = consume_structured_usage()

        if ai_ok and intelligence is not None:
            parsed = {
                "insights": intelligence.business_summary,
                "pain_points": "\n".join(f"- {item}" for item in intelligence.pain_points),
                "recommendations": "\n".join(
                    f"- {item}" for item in intelligence.recommendations
                ),
                "outreach_suggestions": intelligence.outreach_angle,
            }
            pain_block = f"{facts}\n\n{parsed['pain_points']}".strip() if parsed["pain_points"] else facts
            raw_report = f"{facts}\n\nAI INSIGHTS\n{parsed['insights']}"
            if parsed["pain_points"]:
                raw_report += f"\n\nPAIN POINTS\n{parsed['pain_points']}"
            if parsed["outreach_suggestions"]:
                raw_report += f"\n\nOUTREACH SUGGESTIONS\n{parsed['outreach_suggestions']}"
            if structured_usage:
                actual_model_used = f"{structured_usage.provider}/{structured_usage.model_id}"
            else:
                # Fallback: use groq client's model name when structured usage isn't available
                model_name = get_groq_model_name()
                actual_model_used = f"groq/{model_name}" if model_name else ""
        else:
            parsed = {
                "insights": "",
                "pain_points": "",
                "recommendations": "",
                "outreach_suggestions": "",
            }
            pain_block = facts
            raw_report = f"{facts}\n\nAI INSIGHTS\n{ai_text}"
            actual_model_used = ""

        return {
            "ok": True,
            "report": raw_report,
            "checks": checks,
            "score_base": score_base,
            "insights": parsed["insights"],
            "pain_points_text": pain_block,
            "recommendations": parsed["recommendations"],
            "outreach_suggestions": parsed["outreach_suggestions"],
            "ai_ok": ai_ok,
            "ai_error": "" if ai_ok else ai_text,
            "model_used": actual_model_used if ai_ok else "",
        }
    except Exception as e:
        return {
            "ok": False,
            "report": f"Website audit failed: {e}",
            "checks": {},
            "score_base": 0,
            "insights": "",
            "pain_points_text": "",
            "recommendations": "",
            "outreach_suggestions": "",
            "ai_ok": False,
            "ai_error": "",
            "model_used": "",
        }


def generate_outreach_email(
    business_name: str,
    category: str = "",
    website: str = "",
    pain_points: str = "",
    recommendations: str = "",
) -> tuple[bool, str, str]:
    """Generate a personalized cold email draft via AI. Returns (ok, subject_or_error, body)."""
    from backend.ai.groq_client import generate_email_draft_structured

    ok, draft, error = generate_email_draft_structured(
        business_name=business_name,
        category=category,
        website=website,
        pain_points=pain_points,
        recommendations=recommendations,
    )
    if not ok or draft is None:
        return False, error or "Groq did not return a valid email draft.", ""
    body = draft.body.strip()
    call_to_action = draft.call_to_action.strip()
    if call_to_action and call_to_action.casefold() not in body.casefold():
        body = f"{body}\n\n{call_to_action}"
    return True, draft.subject or f"Quick idea for {business_name}", body


# Backward-compatible wrapper for existing imports
# Maps the old scrape_google_maps() call to the new modularized Serper scraper
def _get_scrape_google_maps_impl():
    """Return the scrape_google_maps implementation, handling module migration."""
    try:
        from backend.scrapers.serper_scraper import scrape_google_maps_serper, SerperTransientError
        return scrape_google_maps_serper
    except ImportError:
        # Fallback to inline implementation if scrapers module not available
        return _scrape_google_maps_inline


def _scrape_google_maps_inline(
    query: str,
    limit: int = 20,
    on_page: Callable[[list[dict]], None] | None = None,
) -> list[dict]:
    """
    Inline fallback implementation of scrape_google_maps.
    Used only if scrapers module is not available.
    """
    key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not key:
        raise ValueError("SERPER_API_KEY missing in .env. Add it and restart the server.")
    query = (query or "").strip()
    if not query:
        raise ValueError("Google Maps search query is required.")

    target = int(limit)
    if target < 1:
        raise ValueError("Lead target must be a positive integer.")
    max_pages = max(1, (target + 19) // 20 + 1)
    headers = {"X-API-KEY": key, "Content-Type": "application/json"}

    seen: set[str] = set()
    collected: list[dict] = []
    ll = ""

    for page_num in range(1, max_pages + 1):
        if len(collected) >= target:
            break
        payload: dict = {"q": query, "page": page_num}
        if ll:
            payload["ll"] = ll

        resp = requests.post(SERPER_MAPS_URL, headers=headers, json=payload, timeout=30)
        if resp.status_code == 401 or resp.status_code == 403:
            raise ValueError("Invalid SERPER_API_KEY or unauthorized Serper Maps API request.")
        resp.raise_for_status()
        data = resp.json()

        if page_num == 1:
            ll = (data.get("ll") or "").strip()

        raw_places = data.get("places") or []
        if not raw_places:
            break

        page_batch: list[dict] = []
        for raw in raw_places:
            item = _parse_place(raw)
            if not item:
                continue
            dedupe_key = (
                f"pid:{item['place_id']}"
                if item["place_id"]
                else f"na:{item['business_name'].lower()}|{item['address'].lower()}"
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            collected.append(item)
            page_batch.append(item)
            if len(collected) >= target:
                break

        if page_batch and on_page:
            on_page(page_batch)

        if not page_batch:
            break
        if page_num == 1 and not ll:
            break

    return collected


# Singleton cached reference to implementation
_scrape_google_maps_impl = None

def scrape_google_maps(
    query: str,
    limit: int = 20,
    on_page: Callable[[list[dict]], None] | None = None,
) -> list[dict]:
    """
    Backward-compatible wrapper for scrape_google_maps.
    
    Delegates to the new modularized Serper scraper in backend/scrapers/serper_scraper.py.
    Falls back to inline implementation if the module is not available.
    
    Preserves the exact signature and behavior of the original function.
    """
    global _scrape_google_maps_impl
    if _scrape_google_maps_impl is None:
        _scrape_google_maps_impl = _get_scrape_google_maps_impl()
    return _scrape_google_maps_impl(query=query, limit=limit, on_page=on_page)
