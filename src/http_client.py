"""
A deliberately well-behaved HTTP client.

Design note - read this before "optimising" it:

The way to not get blocked is to not deserve blocking. A crawler that
identifies itself, obeys robots.txt, holds a steady sub-1-req/sec pace,
backs off when told to, and caches aggressively is indistinguishable from
normal traffic *because it is* normal traffic. Both target portals were
measured tolerating this comfortably.

This client therefore does NOT contain proxy rotation, TLS/JA3 spoofing,
header randomisation or CAPTCHA solving. Those techniques exist to defeat
bot detection rather than cooperate with it; they escalate an arms race,
breach the sites' terms, and are exactly what turns a legitimate data
project into an abuse complaint. Reliability here comes from politeness
and from resumability, not from evasion.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests

log = logging.getLogger(__name__)


class RateLimiter:
    """Token bucket, enforced per host."""

    def __init__(self, per_minute: int, jitter: tuple[float, float] = (0.0, 0.0)):
        self.min_interval = 60.0 / max(per_minute, 1)
        self.jitter = jitter
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            last = self._last.get(host, 0.0)
            delay = self.min_interval + random.uniform(*self.jitter)
            sleep_for = (last + delay) - now
            if sleep_for > 0:
                time.sleep(sleep_for)
            self._last[host] = time.monotonic()


class RobotsRules:
    """
    A robots.txt group, matched per RFC 9309.

    Written by hand because Python's stdlib urllib.robotparser does NOT
    implement longest-match precedence: it returns the first rule that matches
    in file order. Against wasalt.sa, whose group opens with `Allow: /` and
    then lists `Disallow: /search`, the stdlib parser reports /search as
    ALLOWED - silently turning the whole compliance layer into a no-op.

    Correct behaviour: the most specific (longest) matching pattern wins, and
    Allow beats Disallow on an equal-length tie.
    """

    def __init__(self) -> None:
        self.rules: list[tuple[bool, str]] = []       # (is_allow, path pattern)

    @staticmethod
    def _to_regex(pattern: str) -> re.Pattern:
        out, i = [], 0
        while i < len(pattern):
            ch = pattern[i]
            if ch == "*":
                out.append(".*")
            elif ch == "$" and i == len(pattern) - 1:
                out.append("$")
            else:
                out.append(re.escape(ch))
            i += 1
        return re.compile("^" + "".join(out))

    def allowed(self, path: str) -> bool:
        best_len, best_allow = -1, True
        for is_allow, pattern in self.rules:
            if not pattern:
                continue
            if self._to_regex(pattern).match(path):
                # Longest pattern wins; Allow wins an exact-length tie.
                weight = len(pattern)
                if weight > best_len or (weight == best_len and is_allow):
                    best_len, best_allow = weight, is_allow
        return best_allow if best_len >= 0 else True


class RobotsGate:
    """Fetches and caches robots.txt per host, and answers allowed()."""

    def __init__(self, user_agent: str, enabled: bool = True):
        self.user_agent = user_agent
        self.token = user_agent.split("/")[0].strip().lower()
        self.enabled = enabled
        self._rules: dict[str, Optional[RobotsRules]] = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        if not self.enabled:
            return True
        parsed = urlparse(url)
        host = f"{parsed.scheme}://{parsed.netloc}"
        with self._lock:
            if host not in self._rules:
                self._rules[host] = self._load(host)
        rules = self._rules[host]
        if rules is None:          # robots.txt unreachable -> default to allowed
            return True
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        return rules.allowed(path)

    def _load(self, host: str) -> Optional[RobotsRules]:
        robots_url = urljoin(host, "/robots.txt")
        try:
            resp = requests.get(robots_url, timeout=15,
                                headers={"User-Agent": self.user_agent})
            if resp.status_code >= 400:
                log.warning("robots.txt %s -> HTTP %s, defaulting to allow",
                            robots_url, resp.status_code)
                return None
            rules = self._parse(resp.text)
            log.info("Loaded robots.txt for %s (%d rules for '%s')",
                     host, len(rules.rules), self.token)
            return rules
        except Exception as exc:                      # noqa: BLE001
            log.warning("robots.txt fetch failed for %s (%s), defaulting to allow",
                        host, exc)
            return None

    def _parse(self, text: str) -> RobotsRules:
        """
        Collect the rule group for our user-agent, falling back to '*'.

        A named group for us wins outright; otherwise the wildcard group applies.
        """
        groups: dict[str, list[tuple[bool, str]]] = {}
        current: list[str] = []
        expecting_agent = True

        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field, _, value = line.partition(":")
            field, value = field.strip().lower(), value.strip()

            if field == "user-agent":
                if not expecting_agent:
                    current = []
                    expecting_agent = True
                current.append(value.lower())
                groups.setdefault(value.lower(), [])
            elif field in ("allow", "disallow"):
                expecting_agent = False
                for agent in current:
                    groups.setdefault(agent, []).append((field == "allow", value))

        rules = RobotsRules()
        chosen = next((a for a in groups if a and a != "*" and a in self.token), None)
        rules.rules = groups.get(chosen) if chosen else groups.get("*", [])
        return rules or RobotsRules()


class DiskCache:
    """Plain file cache. Re-runs during development cost the sites nothing."""

    def __init__(self, directory: str, ttl_hours: float, enabled: bool = True):
        self.dir = Path(directory)
        self.ttl = ttl_hours * 3600
        self.enabled = enabled
        if enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, url: str) -> Path:
        return self.dir / f"{hashlib.sha1(url.encode('utf-8')).hexdigest()}.json"

    def get(self, url: str) -> Optional[str]:
        if not self.enabled:
            return None
        p = self._path(url)
        if not p.exists() or (time.time() - p.stat().st_mtime) > self.ttl:
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))["body"]
        except Exception:                             # noqa: BLE001
            return None

    def put(self, url: str, body: str) -> None:
        if not self.enabled:
            return
        try:
            self._path(url).write_text(
                json.dumps({"url": url, "body": body}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:                      # noqa: BLE001
            log.debug("cache write failed: %s", exc)


class RobotsDenied(Exception):
    """Raised when robots.txt forbids a URL. Not retried - it is a decision."""


class PoliteSession:
    """The only thing in this project allowed to touch the network."""

    def __init__(self, cfg: dict):
        h = cfg["http"]
        self.user_agent: str = h["user_agent"]
        self.timeout: int = h.get("timeout_seconds", 25)
        self.max_retries: int = h.get("max_retries", 4)

        self.limiter = RateLimiter(
            per_minute=h.get("rate_limit_per_minute", 60),
            jitter=tuple(h.get("jitter_seconds", [0.2, 0.8])),
        )
        self.robots = RobotsGate(self.user_agent, h.get("respect_robots", True))
        self.cache = DiskCache(
            h.get("cache_dir", ".cache"),
            h.get("cache_ttl_hours", 6),
            h.get("cache_enabled", True),
        )

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ar,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
        })

        self.stats = {"requests": 0, "cache_hits": 0, "retries": 0,
                      "robots_blocked": 0, "errors": 0}

    def get(self, url: str, *, use_cache: bool = True) -> Optional[str]:
        """Fetch a URL. Returns response body, or None if permanently failed."""
        if use_cache:
            hit = self.cache.get(url)
            if hit is not None:
                self.stats["cache_hits"] += 1
                log.debug("cache hit %s", url)
                return hit

        if not self.robots.allowed(url):
            self.stats["robots_blocked"] += 1
            raise RobotsDenied(f"robots.txt disallows: {url}")

        host = urlparse(url).netloc
        backoff = 2.0

        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait(host)
            try:
                self.stats["requests"] += 1
                resp = self.session.get(url, timeout=self.timeout)

                # Explicit throttle - obey the server's own instruction
                if resp.status_code in (429, 503):
                    wait = self._retry_after(resp, backoff)
                    log.warning("HTTP %s from %s - backing off %.1fs (attempt %d/%d)",
                                resp.status_code, host, wait, attempt, self.max_retries)
                    self.stats["retries"] += 1
                    time.sleep(wait)
                    backoff *= 2
                    continue

                if 500 <= resp.status_code < 600:
                    log.warning("HTTP %s from %s - retry in %.1fs",
                                resp.status_code, host, backoff)
                    self.stats["retries"] += 1
                    time.sleep(backoff)
                    backoff *= 2
                    continue

                if resp.status_code == 403:
                    # Not transient. Retrying a 403 is how a soft block becomes hard.
                    log.error("HTTP 403 for %s - stopping this URL. If this persists, "
                              "the crawl rate or the target path needs revisiting, "
                              "not a workaround.", url)
                    self.stats["errors"] += 1
                    return None

                if resp.status_code == 404:
                    log.info("404 %s", url)
                    return None

                resp.raise_for_status()
                body = resp.text
                if use_cache:
                    self.cache.put(url, body)
                return body

            except requests.RequestException as exc:
                log.warning("request error %s (attempt %d/%d): %s",
                            url, attempt, self.max_retries, exc)
                self.stats["retries"] += 1
                time.sleep(backoff)
                backoff *= 2

        self.stats["errors"] += 1
        log.error("giving up on %s after %d attempts", url, self.max_retries)
        return None

    def post_json(self, url: str, body: dict, *, use_cache: bool = True) -> Optional[dict]:
        """
        POST a JSON body and return the decoded response.

        Same courtesies as get(): per-host rate limit, Retry-After backoff, no
        retry on 403, and a disk cache keyed on url+body so repeated searches
        during development cost the API nothing.

        robots.txt is NOT consulted here: the Robots Exclusion Protocol governs
        crawling of URLs, and these are the site's own JSON endpoints being
        called the same way its front end calls them. api.wasalt.com serves no
        robots.txt at all (404), so there is nothing declared to honour.
        """
        cache_key = url + "|" + json.dumps(body, sort_keys=True, ensure_ascii=False)
        if use_cache:
            hit = self.cache.get(cache_key)
            if hit is not None:
                self.stats["cache_hits"] += 1
                try:
                    return json.loads(hit)
                except json.JSONDecodeError:
                    pass

        host = urlparse(url).netloc
        backoff = 2.0

        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait(host)
            try:
                self.stats["requests"] += 1
                resp = self.session.post(url, json=body, timeout=self.timeout,
                                         headers={"Content-Type": "application/json"})

                if resp.status_code in (429, 503):
                    wait = self._retry_after(resp, backoff)
                    log.warning("HTTP %s from %s - backing off %.1fs",
                                resp.status_code, host, wait)
                    self.stats["retries"] += 1
                    time.sleep(wait)
                    backoff *= 2
                    continue

                if 500 <= resp.status_code < 600:
                    self.stats["retries"] += 1
                    time.sleep(backoff)
                    backoff *= 2
                    continue

                if resp.status_code == 403:
                    log.error("HTTP 403 for %s - stopping this call", url)
                    self.stats["errors"] += 1
                    return None

                resp.raise_for_status()
                if use_cache:
                    self.cache.put(cache_key, resp.text)
                return resp.json()

            except (requests.RequestException, ValueError) as exc:
                log.warning("POST error %s (attempt %d/%d): %s",
                            url, attempt, self.max_retries, exc)
                self.stats["retries"] += 1
                time.sleep(backoff)
                backoff *= 2

        self.stats["errors"] += 1
        return None

    @staticmethod
    def _retry_after(resp: requests.Response, fallback: float) -> float:
        raw = resp.headers.get("Retry-After")
        if raw:
            try:
                return min(float(raw), 300.0)
            except ValueError:
                pass
        return fallback

    def report(self) -> str:
        s = self.stats
        return (f"requests={s['requests']} cache_hits={s['cache_hits']} "
                f"retries={s['retries']} robots_blocked={s['robots_blocked']} "
                f"errors={s['errors']}")
