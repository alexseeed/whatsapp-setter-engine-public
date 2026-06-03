from __future__ import annotations

import asyncio
import re
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from playwright.async_api import BrowserContext, Error as PlaywrightError, Page, async_playwright
except ModuleNotFoundError:  # pragma: no cover - depends on optional runtime dependency
    BrowserContext = Any
    Page = Any
    PlaywrightError = RuntimeError
    async_playwright = None

from ..config import Settings
from ..models import BrowserPlatform, MessageDirection
from ..schemas import BrowserThreadMessagePayload, BrowserThreadSnapshot


@dataclass
class _PlatformRuntime:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    playwright: Any | None = None
    context: BrowserContext | None = None
    page: Page | None = None


_RUNTIMES: dict[str, _PlatformRuntime] = {}


def _runtime_for(platform: str) -> _PlatformRuntime:
    normalized = (platform or "").strip().lower()
    runtime = _RUNTIMES.get(normalized)
    if runtime is None:
        runtime = _PlatformRuntime()
        _RUNTIMES[normalized] = runtime
    return runtime


class PlaywrightBrowserCopilotClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def launch_platform_inbox(
        self,
        platform: BrowserPlatform | str,
    ) -> dict[str, Any]:
        normalized = self._normalize_platform(platform)
        runtime = _runtime_for(normalized)
        async with runtime.lock:
            page = await self._ensure_page_locked(normalized, runtime)
            await self._open_platform_home(page, normalized)
            with suppress(Exception):
                await page.bring_to_front()
            return await self._inspect_platform_state_locked(page, normalized)

    async def inspect_platform_state(
        self,
        platform: BrowserPlatform | str,
    ) -> dict[str, Any]:
        normalized = self._normalize_platform(platform)
        runtime = _runtime_for(normalized)
        async with runtime.lock:
            page = await self._ensure_page_locked(normalized, runtime)
            return await self._inspect_platform_state_locked(page, normalized)

    async def close_platform(
        self,
        platform: BrowserPlatform | str,
    ) -> dict[str, Any]:
        normalized = self._normalize_platform(platform)
        runtime = _runtime_for(normalized)
        async with runtime.lock:
            if runtime.page is not None and not runtime.page.is_closed():
                with suppress(Exception):
                    await runtime.page.close()
            if runtime.context is not None:
                with suppress(Exception):
                    await runtime.context.close()
            if runtime.playwright is not None:
                with suppress(Exception):
                    await runtime.playwright.stop()
            runtime.page = None
            runtime.context = None
            runtime.playwright = None
        return {
            "platform": normalized,
            "status": "closed",
        }

    async def sync_warm_threads(
        self,
        platform: BrowserPlatform | str,
        *,
        limit: int = 8,
    ) -> list[BrowserThreadSnapshot]:
        normalized = self._normalize_platform(platform)
        runtime = _runtime_for(normalized)
        async with runtime.lock:
            page = await self._ensure_page_locked(normalized, runtime)
            if normalized == BrowserPlatform.SKOOL.value:
                await self._prepare_skool_chat_surface(page)
            else:
                await page.goto(self.settings.get_browser_inbox_url(normalized), wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)

            candidates = await self._collect_thread_candidates(page, normalized, limit=limit)
            snapshots: list[BrowserThreadSnapshot] = []
            for candidate in candidates[:limit]:
                try:
                    snapshot = await asyncio.wait_for(
                        self._capture_thread(page, normalized, candidate),
                        timeout=12,
                    )
                except Exception:
                    if page.is_closed():
                        raise
                    continue
                if snapshot and snapshot.messages:
                    snapshots.append(snapshot)
            return snapshots

    async def send_message(
        self,
        platform: BrowserPlatform | str,
        *,
        thread_key: str,
        thread_url: str | None,
        text: str,
    ) -> dict[str, Any]:
        normalized = self._normalize_platform(platform)
        runtime = _runtime_for(normalized)
        async with runtime.lock:
            page = await self._ensure_page_locked(normalized, runtime)
            await self._open_thread(page, normalized, thread_key=thread_key, thread_url=thread_url)
            await self._verify_expected_thread(page, normalized, thread_key=thread_key, thread_url=thread_url)

            composer = await self._first_visible_locator(page, self._composer_selectors(normalized))
            if composer is None:
                raise RuntimeError(f"No visible composer found for {normalized}")

            existing_messages = await self._extract_messages(page, normalized)
            await self._fill_composer(page, normalized, composer, text)

            send_button = await self._first_visible_locator(page, self._send_button_selectors(normalized))
            if send_button is not None:
                if await send_button.is_enabled():
                    await send_button.click()
                else:
                    raise RuntimeError(f"Send button disabled on {normalized}")
            else:
                await page.keyboard.press("Enter")

            await self._verify_message_sent(
                page,
                normalized,
                expected_text=text,
                existing_messages=existing_messages,
            )
            return {
                "status": "sent",
                "thread_key": thread_key,
                "thread_url": page.url,
            }

    async def close_all(self) -> None:
        for runtime in list(_RUNTIMES.values()):
            async with runtime.lock:
                if runtime.page is not None and not runtime.page.is_closed():
                    with suppress(Exception):
                        await runtime.page.close()
                if runtime.context is not None:
                    with suppress(Exception):
                        await runtime.context.close()
                if runtime.playwright is not None:
                    with suppress(Exception):
                        await runtime.playwright.stop()
                runtime.page = None
                runtime.context = None
                runtime.playwright = None

    def _normalize_platform(self, platform: BrowserPlatform | str) -> str:
        if isinstance(platform, BrowserPlatform):
            return platform.value
        normalized = (platform or "").strip().lower()
        if normalized not in {BrowserPlatform.LINKEDIN.value, BrowserPlatform.SKOOL.value}:
            raise KeyError(f"Unsupported browser copilot platform: {platform}")
        return normalized

    async def _ensure_page(self, platform: str) -> Page:
        runtime = _runtime_for(platform)
        async with runtime.lock:
            return await self._ensure_page_locked(platform, runtime)

    async def _ensure_page_locked(self, platform: str, runtime: _PlatformRuntime) -> Page:
        if async_playwright is None:
            raise RuntimeError("playwright is not installed in this runtime")
        headless = self.settings.get_browser_headless(platform)
        if runtime.context is None:
            playwright = await async_playwright().start()
            profile_dir = Path(self.settings.get_browser_profile_dir(platform)).expanduser().resolve()
            profile_dir.mkdir(parents=True, exist_ok=True)
            launch_args = ["--disable-blink-features=AutomationControlled"]
            launch_kwargs: dict[str, Any] = {}
            browser_executable_path = self.settings.get_browser_executable_path()
            browser_channel = None if browser_executable_path else self.settings.get_browser_channel()
            if browser_executable_path:
                launch_kwargs["executable_path"] = browser_executable_path
            elif browser_channel:
                launch_kwargs["channel"] = browser_channel
            onepassword_extension_dir = None if headless else self.settings.get_onepassword_extension_dir()
            if onepassword_extension_dir:
                launch_args.extend(
                    [
                        f"--disable-extensions-except={onepassword_extension_dir}",
                        f"--load-extension={onepassword_extension_dir}",
                    ]
                )
                launch_kwargs["ignore_default_args"] = ["--disable-extensions"]
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=headless,
                viewport={"width": 1440, "height": 960},
                args=launch_args,
                **launch_kwargs,
            )
            runtime.playwright = playwright
            runtime.context = context
        try:
            if runtime.page is None or runtime.page.is_closed():
                runtime.page = runtime.context.pages[0] if runtime.context.pages else await runtime.context.new_page()
        except Exception:
            await self._reset_runtime_locked(runtime)
            return await self._ensure_page_locked(platform, runtime)
        return runtime.page

    async def _reset_runtime_locked(self, runtime: _PlatformRuntime) -> None:
        if runtime.page is not None and not runtime.page.is_closed():
            with suppress(Exception):
                await runtime.page.close()
        if runtime.context is not None:
            with suppress(Exception):
                await runtime.context.close()
        if runtime.playwright is not None:
            with suppress(Exception):
                await runtime.playwright.stop()
        runtime.page = None
        runtime.context = None
        runtime.playwright = None

    async def _open_platform_home(self, page: Page, platform: str) -> None:
        target_url = self.settings.get_browser_inbox_url(platform)
        current_url = (page.url or "").strip()
        if current_url != target_url:
            await page.goto(target_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(1200)
        if platform == BrowserPlatform.SKOOL.value:
            with suppress(Exception):
                await self._prepare_skool_chat_surface(page)

    async def _inspect_platform_state_locked(self, page: Page, platform: str) -> dict[str, Any]:
        title = ""
        with suppress(Exception):
            title = (await page.title()) or ""
        body_preview = ""
        with suppress(Exception):
            body_preview = ((await page.locator("body").inner_text()) or "").strip()[:1200]

        thread_list_visible = await self._has_visible_locator(page, self._thread_selectors(platform))
        composer_visible = await self._has_visible_locator(page, self._composer_selectors(platform))
        send_button_visible = await self._has_visible_locator(page, self._send_button_selectors(platform))
        chat_launcher_visible = await self._has_visible_locator(
            page,
            ["button.styled__ChatNotificationsIconButton-sc-14ipnak-0"],
        )
        state = self._classify_platform_state(
            platform,
            url=(page.url or "").strip(),
            title=title,
            body_text=body_preview,
            thread_list_visible=thread_list_visible,
            composer_visible=composer_visible,
            send_button_visible=send_button_visible,
            chat_launcher_visible=chat_launcher_visible,
        )
        return {
            **state,
            "profile_dir": self.settings.get_browser_profile_dir(platform),
            "browser_path": self.settings.get_browser_executable_path(),
            "headless": self.settings.get_browser_headless(platform),
        }

    def _classify_platform_state(
        self,
        platform: str,
        *,
        url: str,
        title: str,
        body_text: str,
        thread_list_visible: bool,
        composer_visible: bool,
        send_button_visible: bool,
        chat_launcher_visible: bool,
    ) -> dict[str, Any]:
        lower_url = (url or "").strip().lower()
        lower_title = (title or "").strip().lower()
        lower_body = re.sub(r"\s+", " ", (body_text or "")).strip().lower()

        login_markers = {
            BrowserPlatform.LINKEDIN.value: (
                "linkedin.com/login",
                "/checkpoint/",
                "/authwall",
                "anmelden",
                "sign in",
                "security verification",
                "verify your identity",
            ),
            BrowserPlatform.SKOOL.value: (
                "skool.com/login",
                "/login",
                "log in",
                "anmelden",
                "sign in",
                "continue with google",
            ),
        }
        restriction_markers = {
            BrowserPlatform.LINKEDIN.value: (
                "temporarily restricted",
                "restricted your account",
                "we've restricted your account",
                "we’ve restricted your account",
                "detected the use of software that automates activity",
            ),
            BrowserPlatform.SKOOL.value: (),
        }
        restricted = any(
            marker in lower_url or marker in lower_title or marker in lower_body
            for marker in restriction_markers[platform]
        )
        needs_login = any(marker in lower_url or marker in lower_title or marker in lower_body for marker in login_markers[platform])
        logged_in = not needs_login and (
            composer_visible or thread_list_visible or (platform == BrowserPlatform.SKOOL.value and chat_launcher_visible)
        )
        ready = logged_in and (thread_list_visible or composer_visible or (platform == BrowserPlatform.SKOOL.value and chat_launcher_visible))

        if restricted:
            status = "restricted"
            detail = "LinkedIn meldet eine temporaere Account-Restriktion; der Copilot darf nicht senden."
        elif ready:
            status = "ready"
            detail = "Browser ist offen und der Copilot kann die Plattform bedienen."
        elif needs_login:
            status = "login_required"
            detail = "Bitte im sichtbaren Browserfenster einloggen."
        elif "about:blank" in lower_url or not lower_url:
            status = "idle"
            detail = "Browser ist gestartet, aber noch nicht auf der Plattform."
        else:
            status = "loading"
            detail = "Browser ist offen, die Plattformoberflaeche ist aber noch nicht bereit."

        return {
            "platform": platform,
            "status": status,
            "detail": detail,
            "logged_in": logged_in,
            "needs_login": needs_login,
            "restricted": restricted,
            "ready": ready,
            "thread_list_visible": thread_list_visible,
            "composer_visible": composer_visible,
            "send_button_visible": send_button_visible,
            "chat_launcher_visible": chat_launcher_visible,
            "url": url,
            "title": title,
        }

    async def _collect_thread_candidates(
        self,
        page: Page,
        platform: str,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        if platform == BrowserPlatform.LINKEDIN.value:
            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            max_rounds = max(8, min(limit * 3, 120))
            stagnant_rounds = 0
            for _ in range(max_rounds):
                before_count = len(items)
                chunk = await page.evaluate(
                    """() => {
                        const rows = Array.from(document.querySelectorAll('li.msg-conversation-listitem'));
                        return rows.map((row, index) => {
                            const rawText = (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim();
                            const lines = (row.innerText || row.textContent || '')
                                .split('\\n')
                                .map(part => part.replace(/\\s+/g, ' ').trim())
                                .filter(Boolean);
                            const displayName =
                                lines.find(line => !/^(sie:|you:|aktuelle unterhaltung|current conversation)$/i.test(line)) ||
                                lines[0] ||
                                rawText ||
                                'Thread';
                            const anchor = row.querySelector("a[href*='/messaging/thread/']");
                            const href = anchor ? anchor.href : null;
                            return {
                                thread_url: href || null,
                                thread_key: displayName,
                                display_name: displayName,
                                thread_index: index,
                                unread: /\\bungelesen\\b|\\bunread\\b|new message/i.test(rawText),
                                preview_text: rawText,
                            };
                        });
                    }""",
                )
                for item in chunk:
                    key = str(item.get("thread_key") or "").strip()
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    items.append(item)
                if len(items) >= limit:
                    break
                if len(items) == before_count:
                    stagnant_rounds += 1
                else:
                    stagnant_rounds = 0
                if stagnant_rounds >= 3:
                    break
                if not await self._scroll_linkedin_thread_list(page):
                    break
                await page.wait_for_timeout(500)
            return items[:limit]

        if platform == BrowserPlatform.SKOOL.value:
            await self._open_skool_thread_list(page)
            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            max_rounds = max(8, min(limit * 3, 120))
            stagnant_rounds = 0
            for _ in range(max_rounds):
                before_count = len(items)
                chunk = await page.evaluate(
                    """() => {
                        const usernames = Array.from(
                            document.querySelectorAll('div.styled__UsernameWrapper-sc-5xhq84-10')
                        );
                        const rows = [];
                        for (const el of usernames) {
                            const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                            if (!text) continue;
                            const row =
                                el.closest('button, a, div[role="button"], li') ||
                                el.parentElement ||
                                el;
                            const rowText = (row.innerText || row.textContent || text)
                                .replace(/\\s+/g, ' ')
                                .trim();
                            rows.push({
                                thread_url: null,
                                thread_key: text,
                                display_name: text,
                                unread: /\\bunread\\b|\\bneu\\b|\\bnew\\b/i.test(rowText),
                                preview_text: rowText,
                            });
                        }
                        return rows;
                    }""",
                )
                for item in chunk:
                    key = str(item.get("thread_key") or "").strip()
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    items.append(item)
                if len(items) >= limit:
                    break
                if len(items) == before_count:
                    stagnant_rounds += 1
                else:
                    stagnant_rounds = 0
                if stagnant_rounds >= 3:
                    break
                moved = await page.evaluate(
                    """() => {
                        const usernames = Array.from(
                            document.querySelectorAll('div.styled__UsernameWrapper-sc-5xhq84-10')
                        );
                        for (const el of usernames) {
                            let node = el.parentElement;
                            while (node) {
                                const style = window.getComputedStyle(node);
                                const overflowY = style.overflowY || '';
                                if (node.scrollHeight > node.clientHeight + 24 && /(auto|scroll)/i.test(overflowY)) {
                                    const before = node.scrollTop;
                                    node.scrollBy(0, Math.max(node.clientHeight * 0.85, 320));
                                    return node.scrollTop > before;
                                }
                                node = node.parentElement;
                            }
                        }
                        return false;
                    }""",
                )
                if not moved:
                    break
                await page.wait_for_timeout(500)
            return items[:limit]

        selectors = self._thread_selectors(platform)
        for selector in selectors:
            try:
                items = await page.locator(selector).evaluate_all(
                    """(elements, limit) => {
                        const rows = [];
                        for (const el of elements.slice(0, limit * 3)) {
                            const href = el.href ? new URL(el.href, window.location.href).toString() : "";
                            const text = (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                            if (!href && !text) continue;
                            rows.push({
                                thread_url: href || null,
                                thread_key: href || text || String(rows.length),
                                display_name: text || "Thread",
                                unread: /unread|neu|new/i.test((el.className || "") + " " + text),
                            });
                        }
                        return rows;
                    }""",
                    limit,
                )
            except PlaywrightError:
                items = []
            deduped: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in items:
                key = str(item.get("thread_key") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                deduped.append(item)
            if deduped:
                return deduped[:limit]
        return []

    async def _capture_thread(
        self,
        page: Page,
        platform: str,
        candidate: dict[str, Any],
    ) -> BrowserThreadSnapshot | None:
        await self._open_thread(
            page,
            platform,
            thread_key=str(candidate.get("thread_key") or ""),
            thread_url=candidate.get("thread_url"),
            thread_index=candidate.get("thread_index"),
        )
        messages = await self._extract_messages(page, platform)
        if not messages:
            return None

        profile_url = await self._extract_profile_url(page, platform)
        candidate_name = str(candidate.get("display_name") or "").strip()
        display_name = candidate_name if platform == BrowserPlatform.LINKEDIN.value else await self._extract_display_name(page, platform)
        can_send = await self._first_visible_locator(page, self._composer_selectors(platform)) is not None
        thread_key = str(candidate.get("thread_key") or page.url)
        thread_url = str(candidate.get("thread_url") or page.url)

        return BrowserThreadSnapshot(
            platform=platform,
            thread_key=thread_key,
            display_name=display_name or candidate_name or "Thread",
            thread_url=thread_url,
            profile_url=profile_url,
            unread=bool(candidate.get("unread")),
            can_send=can_send,
            messages=messages,
            meta={
                "page_url": page.url,
                "preview_text": candidate.get("preview_text"),
            },
        )

    async def _open_thread(
        self,
        page: Page,
        platform: str,
        *,
        thread_key: str,
        thread_url: str | None,
        thread_index: int | None = None,
    ) -> None:
        if platform == BrowserPlatform.LINKEDIN.value:
            if "linkedin.com/messaging" not in (page.url or ""):
                await page.goto(self.settings.get_browser_inbox_url(platform), wait_until="domcontentloaded")
                await page.wait_for_timeout(1200)
            if thread_key:
                expected_key = self._normalize_thread_label(thread_key)
                if await self._linkedin_current_thread_matches(page, expected_key):
                    return
            if thread_url:
                target_url = str(thread_url).strip()
                if target_url:
                    if page.url != target_url:
                        await page.goto(target_url, wait_until="commit", timeout=10000)
                        await page.wait_for_timeout(1200)
                    if thread_key:
                        expected_key = self._normalize_thread_label(thread_key)
                        if await self._linkedin_current_thread_matches(
                            page,
                            expected_key,
                            target_url=target_url,
                        ):
                            return
                    else:
                        return
            if thread_index is not None and thread_key:
                expected_key = self._normalize_thread_label(thread_key)
                with suppress(Exception):
                    if await self._click_linkedin_thread_row_by_index(page, int(thread_index), expected_key):
                        return
            if thread_key:
                expected_key = self._normalize_thread_label(thread_key)
                if await self._scan_and_open_linkedin_thread(page, expected_key):
                    return
                await self._scroll_linkedin_thread_list(page, to_top=True)
                if await self._scan_and_open_linkedin_thread(page, expected_key):
                    return
            raise RuntimeError(f"Could not open LinkedIn thread {thread_key}")

        if platform == BrowserPlatform.SKOOL.value:
            await self._open_skool_thread_list(page)
            if thread_key:
                expected_key = self._normalize_thread_label(thread_key)
                if await self._scan_and_open_skool_thread(page, expected_key):
                    return
                await self._scroll_skool_thread_list(page, to_top=True)
                if await self._scan_and_open_skool_thread(page, expected_key):
                    return
                raise RuntimeError(f"Could not open Skool thread {thread_key}")
            raise RuntimeError("Skool thread key missing")

        target_url = str(thread_url or "").strip() or thread_key
        if target_url and target_url.startswith("http"):
            if page.url != target_url:
                await page.goto(target_url, wait_until="domcontentloaded")
                await page.wait_for_timeout(1200)
            return

        selectors = self._thread_selectors(platform)
        for selector in selectors:
            locator = page.locator(selector)
            with suppress(Exception):
                count = await locator.count()
                for idx in range(min(count, 25)):
                    candidate = locator.nth(idx)
                    text = (await candidate.inner_text()).strip()
                    href = ""
                    with suppress(Exception):
                        href = (await candidate.get_attribute("href") or "").strip()
                    if thread_key and thread_key in {text, href}:
                        await candidate.click()
                        await page.wait_for_timeout(1200)
                        return
        raise RuntimeError(f"Could not open thread {thread_key} on {platform}")

    async def _extract_display_name(self, page: Page, platform: str) -> str | None:
        selectors = {
            "linkedin": ["h2", "h3", ".msg-thread__link-to-profile", ".msg-s-message-group__name"],
            "skool": [
                "div.styled__ChatModalHeader-sc-f4viec-2 div.styled__UsernameWrapper-sc-24o0l3-0",
                "div.styled__ChatModalHeader-sc-f4viec-2",
                "h1",
                "h2",
                "h3",
                "[class*='name']",
                "[class*='title']",
            ],
        }.get(platform, ["h1", "h2", "h3"])
        locator = await self._first_visible_locator(page, selectors)
        if locator is None:
            return None
        with suppress(Exception):
            text = (await locator.inner_text()).strip()
            if text:
                return re.sub(r"\s+", " ", text)
        return None

    async def _extract_profile_url(self, page: Page, platform: str) -> str | None:
        selectors = {
            "linkedin": ["a[href*='linkedin.com/in/']", "a[href*='/in/']"],
            "skool": [
                "div.styled__ChatModalHeader-sc-f4viec-2 a[href*='/@']",
                "div.styled__ChatModalHeader-sc-f4viec-2 a[href*='/members/']",
                "a[href*='/u/']",
                "a[href*='/members/']",
            ],
        }.get(platform, ["a[href]"])
        locator = await self._first_visible_locator(page, selectors)
        if locator is None:
            return None
        with suppress(Exception):
            href = (await locator.get_attribute("href") or "").strip()
            if href:
                if href.startswith("/"):
                    base = "https://www.linkedin.com" if platform == "linkedin" else "https://www.skool.com"
                    return f"{base}{href}"
                return href
        return None

    async def _extract_messages(
        self,
        page: Page,
        platform: str,
    ) -> list[BrowserThreadMessagePayload]:
        if platform == BrowserPlatform.LINKEDIN.value:
            raw_messages = await page.evaluate(
                """senderName => {
                    const selectors = [
                        '.msg-s-message-list__event',
                        '.msg-s-event-listitem',
                        '[data-view-name*="message-list-item"]',
                        'li[class*="msg-s-message-list"]'
                    ];
                    let nodes = [];
                    for (const selector of selectors) {
                        nodes = Array.from(document.querySelectorAll(selector));
                        if (nodes.length) break;
                    }
                    const rows = [];
                    for (const node of nodes) {
                        const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (!text || text.length < 2) continue;
                        const authorSelectors = [
                            '.msg-s-message-group__name',
                            '.msg-s-event-listitem__participant',
                            '[class*="author"]',
                            '[class*="sender"]',
                            '[class*="name"]',
                            'strong',
                            'header',
                            'h3',
                            'h4'
                        ];
                        let author = '';
                        for (const selector of authorSelectors) {
                            const el = node.querySelector(selector);
                            if (el && (el.innerText || el.textContent || '').trim()) {
                                author = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                                break;
                            }
                        }
                        const classBlob = ((node.className || '') + ' ' + ((node.parentElement || {}).className || '')).toLowerCase();
                        const lowerAuthor = author.toLowerCase();
                        const lowerSender = (senderName || '').toLowerCase();
                        const lowerText = text.toLowerCase();
                        const selfHint =
                            classBlob.includes('self') ||
                            classBlob.includes('outgoing') ||
                            classBlob.includes('you') ||
                            lowerAuthor === 'you' ||
                            lowerAuthor === 'du' ||
                            (!!lowerSender && !!author && lowerAuthor.includes(lowerSender)) ||
                            (!!lowerSender && lowerText.includes(lowerSender));
                        rows.push({
                            external_message_id: node.getAttribute('data-id') || node.getAttribute('data-event-urn') || null,
                            direction: selfHint ? 'outbound' : 'inbound',
                            text,
                            author_name: author || null,
                        });
                    }
                    return rows;
                }""",
                self.settings.browser_copilot_sender_name,
            )
            messages: list[BrowserThreadMessagePayload] = []
            for item in raw_messages or []:
                raw_text = str(item.get("text") or "").strip()
                text = self._clean_linkedin_message_text(raw_text, str(item.get("author_name") or "").strip())
                if not text:
                    continue
                direction = str(item.get("direction") or MessageDirection.INBOUND.value).strip().lower()
                messages.append(
                    BrowserThreadMessagePayload(
                        external_message_id=item.get("external_message_id"),
                        direction=direction if direction in {"inbound", "outbound"} else MessageDirection.INBOUND.value,
                        text=text,
                        author_name=item.get("author_name"),
                    )
                )
            return messages[-20:]

        if platform == BrowserPlatform.SKOOL.value:
            raw_messages = await page.evaluate(
                """senderName => {
                    const bubbles = Array.from(
                        document.querySelectorAll('div.styled__ChatBubble-sc-cfaah3-8')
                    );
                    const rows = [];
                    for (const bubble of bubbles) {
                        const text = (bubble.innerText || bubble.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (!text) continue;
                        const authorEl = bubble.querySelector('div.styled__UserNameWrapper-sc-24o0l3-0');
                        const author = (authorEl?.innerText || authorEl?.textContent || '').replace(/\\s+/g, ' ').trim();
                        const direction = author && senderName && author.toLowerCase().includes(senderName.toLowerCase())
                            ? 'outbound'
                            : 'inbound';
                        rows.push({
                            external_message_id: bubble.getAttribute('data-id') || null,
                            direction,
                            text,
                            author_name: author || null,
                        });
                    }
                    return rows;
                }""",
                self.settings.browser_copilot_sender_name,
            )
            messages: list[BrowserThreadMessagePayload] = []
            for item in raw_messages or []:
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                direction = str(item.get("direction") or MessageDirection.INBOUND.value).strip().lower()
                messages.append(
                    BrowserThreadMessagePayload(
                        external_message_id=item.get("external_message_id"),
                        direction=direction if direction in {"inbound", "outbound"} else MessageDirection.INBOUND.value,
                        text=text,
                        author_name=item.get("author_name"),
                    )
                )
            return messages[-20:]

        raw_messages = await page.evaluate(
            """platform => {
                const selectorMap = {
                    linkedin: [
                        '.msg-s-message-list__event',
                        '.msg-s-event-listitem',
                        '[data-view-name*="message-list-item"]',
                        'li[class*="msg-s-message-list"]'
                    ],
                    skool: [
                        '[data-testid*="message"]',
                        '[class*="chat-message"]',
                        '[class*="message-item"]',
                        '[class*="messageRow"]'
                    ],
                };
                const selectors = selectorMap[platform] || [];
                let nodes = [];
                for (const selector of selectors) {
                    nodes = Array.from(document.querySelectorAll(selector));
                    if (nodes.length) break;
                }
                const rows = [];
                for (const node of nodes) {
                    const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!text || text.length < 2) continue;
                    const authorSelectors = [
                        '.msg-s-message-group__name',
                        '.msg-s-event-listitem__participant',
                        '[class*="author"]',
                        '[class*="sender"]',
                        '[class*="name"]',
                        'strong',
                        'header',
                        'h3',
                        'h4'
                    ];
                    let author = '';
                    for (const selector of authorSelectors) {
                        const el = node.querySelector(selector);
                        if (el && (el.innerText || el.textContent || '').trim()) {
                            author = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                            break;
                        }
                    }
                    const classBlob = ((node.className || '') + ' ' + ((node.parentElement || {}).className || '')).toLowerCase();
                    const lowerAuthor = author.toLowerCase();
                    const selfHint = classBlob.includes('self') || classBlob.includes('outgoing') || classBlob.includes('you') || lowerAuthor === 'you' || lowerAuthor === 'du';
                    rows.push({
                        external_message_id: node.getAttribute('data-id') || node.getAttribute('data-event-urn') || null,
                        direction: selfHint ? 'outbound' : 'inbound',
                        text,
                        author_name: author || null,
                    });
                }
                return rows;
            }""",
            platform,
        )
        messages: list[BrowserThreadMessagePayload] = []
        for item in raw_messages or []:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            direction = str(item.get("direction") or MessageDirection.INBOUND.value).strip().lower()
            messages.append(
                BrowserThreadMessagePayload(
                    external_message_id=item.get("external_message_id"),
                    direction=direction if direction in {"inbound", "outbound"} else MessageDirection.INBOUND.value,
                    text=text,
                    author_name=item.get("author_name"),
                )
            )
        return messages[-20:]

    async def _verify_expected_thread(
        self,
        page: Page,
        platform: str,
        *,
        thread_key: str,
        thread_url: str | None,
    ) -> None:
        if thread_url:
            expected_url = str(thread_url).strip()
            if expected_url:
                with suppress(Exception):
                    await page.wait_for_url(re.compile(re.escape(expected_url)), timeout=8000)
                current_url = (page.url or "").strip()
                if current_url == expected_url:
                    return
                expected_path = re.sub(r"^https?://[^/]+", "", expected_url)
                current_path = re.sub(r"^https?://[^/]+", "", current_url)
                if expected_path and current_path == expected_path:
                    return
                raise RuntimeError(f"Opened wrong thread on {platform}: expected {expected_url}, got {current_url}")

        if platform != BrowserPlatform.LINKEDIN.value or not thread_key:
            return
        current_name = (await self._extract_display_name(page, platform) or "").strip().lower()
        expected_name = (thread_key or "").strip().lower()
        active_label = (await self._extract_active_linkedin_thread_label(page) or "").strip().lower()
        placeholder_names = {
            "insgesamt 0 mitteilungen",
            "0 mitteilungen",
            "0 notifications total",
            "nachrichten",
            "messages",
        }
        if current_name in placeholder_names:
            current_name = ""
        if current_name and expected_name and expected_name in current_name:
            return
        if active_label and expected_name and expected_name in active_label:
            return
        if current_name and expected_name and expected_name not in current_name:
            raise RuntimeError(f"Opened wrong LinkedIn conversation: expected {thread_key}, got {current_name}")
        if active_label and expected_name and expected_name not in active_label:
            raise RuntimeError(f"Opened wrong LinkedIn conversation: expected {thread_key}, got {active_label}")

    async def _extract_active_linkedin_thread_label(self, page: Page) -> str | None:
        return await page.evaluate(
            """() => {
                const rows = Array.from(document.querySelectorAll('li.msg-conversation-listitem'));
                for (const row of rows) {
                    const text = (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!text) continue;
                    if (/aktuelle unterhaltung|current conversation|active conversation/i.test(text)) {
                        return text;
                    }
                    const ariaCurrent = row.getAttribute('aria-current') || '';
                    if (ariaCurrent && ariaCurrent.toLowerCase() !== 'false') {
                        return text;
                    }
                    if (row.querySelector('.msg-conversations-container__convo-item-link--active')) {
                        return text;
                    }
                }
                return null;
            }"""
        )

    async def _fill_composer(self, page: Page, platform: str, composer, text: str) -> None:
        await composer.click()
        tag_name = (await composer.evaluate("el => (el.tagName || '').toLowerCase()")).strip()
        if tag_name in {"textarea", "input"}:
            await composer.fill(text)
            return
        if platform == BrowserPlatform.LINKEDIN.value:
            await self._fill_linkedin_composer(page, platform, composer, text)
            return

        await composer.evaluate(
            """el => {
                el.focus();
                el.innerHTML = '';
                el.textContent = '';
            }"""
        )
        try:
            await composer.press("Meta+A")
        except Exception:
            pass
        try:
            await composer.type(text, delay=25)
        except Exception:
            await page.keyboard.insert_text(text)
        current_text = await self._read_composer_text(composer)
        if text.strip() and text.strip() not in current_text:
            await composer.evaluate(
                """(el, value) => {
                    const html = value
                        .split('\\n')
                        .map(line => line || '<br>')
                        .join('<br>');
                    el.focus();
                    el.innerHTML = html;
                    el.dispatchEvent(new InputEvent('input', {
                        bubbles: true,
                        cancelable: true,
                        inputType: 'insertText',
                        data: value,
                    }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                text,
            )
            await page.wait_for_timeout(250)
            current_text = await self._read_composer_text(composer)
        if text.strip() and text.strip() not in current_text:
            raise RuntimeError(f"Composer did not accept text on {platform}")

    async def _fill_linkedin_composer(self, page: Page, platform: str, composer, text: str) -> None:
        expected_normalized = self._normalize_compare_text(text)
        last_text = ""
        for strategy in (
            self._linkedin_type_with_keyboard,
            self._linkedin_insert_text,
            self._linkedin_execcommand_insert,
        ):
            await composer.click()
            with suppress(Exception):
                await page.keyboard.press("Meta+A")
            with suppress(Exception):
                await page.keyboard.press("Backspace")
            with suppress(Exception):
                await page.keyboard.press("Delete")
            await page.wait_for_timeout(150)
            await strategy(page, composer, text)
            await page.wait_for_timeout(350)
            last_text = await self._read_composer_text(composer)
            normalized_current = self._normalize_compare_text(last_text)
            if expected_normalized and expected_normalized not in normalized_current:
                continue
            if await self._is_send_button_enabled(page, platform):
                return
        raise RuntimeError(
            f"LinkedIn composer did not become sendable; composer_text={last_text!r}"
        )

    async def _linkedin_type_with_keyboard(self, page: Page, composer, text: str) -> None:
        await composer.focus()
        await page.keyboard.type(text, delay=32)

    async def _linkedin_insert_text(self, page: Page, composer, text: str) -> None:
        await composer.focus()
        await page.keyboard.insert_text(text)

    async def _linkedin_execcommand_insert(self, _page: Page, composer, text: str) -> None:
        await composer.evaluate(
            """(el, value) => {
                el.focus();
                const selection = window.getSelection();
                if (selection) {
                    selection.removeAllRanges();
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    range.collapse(true);
                    selection.addRange(range);
                }
                document.execCommand('insertText', false, value);
            }""",
            text,
        )

    async def _is_send_button_enabled(self, page: Page, platform: str) -> bool:
        send_button = await self._first_visible_locator(page, self._send_button_selectors(platform))
        if send_button is None:
            return True
        with suppress(Exception):
            aria_disabled = (await send_button.get_attribute("aria-disabled") or "").strip().lower()
            if aria_disabled == "true":
                return False
        with suppress(Exception):
            return await send_button.is_enabled()
        return False

    async def _read_composer_text(self, composer) -> str:
        with suppress(Exception):
            value = await composer.evaluate(
                """el => {
                    const raw = el.value ?? el.innerText ?? el.textContent ?? '';
                    return String(raw).replace(/\\s+/g, ' ').trim();
                }"""
            )
            if value:
                return str(value).strip()
        with suppress(Exception):
            return (await composer.inner_text()).strip()
        return ""

    async def _verify_message_sent(
        self,
        page: Page,
        platform: str,
        *,
        expected_text: str,
        existing_messages: list[BrowserThreadMessagePayload],
    ) -> None:
        expected_normalized = self._normalize_compare_text(expected_text)
        previous_matches = self._count_matching_outbounds(existing_messages, expected_normalized)
        last_error: str | None = None
        for _ in range(8):
            await page.wait_for_timeout(700)
            current_messages = await self._extract_messages(page, platform)
            current_matches = self._count_matching_outbounds(current_messages, expected_normalized)
            if current_matches > previous_matches:
                return
            if current_messages:
                last_error = current_messages[-1].text
                if self._is_expected_message_text(current_messages[-1].text, expected_normalized):
                    composer = await self._first_visible_locator(page, self._composer_selectors(platform))
                    composer_text = await self._read_composer_text(composer) if composer is not None else ""
                    if not self._normalize_compare_text(composer_text):
                        return
        raise RuntimeError(
            f"Send not verified in DOM on {platform}; expected outbound containing: {expected_text[:80]!r}; "
            f"last_seen={last_error!r}"
        )

    def _count_matching_outbounds(
        self,
        messages: list[BrowserThreadMessagePayload],
        expected_normalized: str,
    ) -> int:
        matches = 0
        for message in messages:
            if str(message.direction) != MessageDirection.OUTBOUND.value:
                continue
            normalized = self._normalize_compare_text(message.text)
            if normalized == expected_normalized or expected_normalized in normalized:
                matches += 1
        return matches

    def _is_expected_message_text(self, text: str, expected_normalized: str) -> bool:
        normalized = self._normalize_compare_text(text)
        return bool(expected_normalized) and (
            normalized == expected_normalized or expected_normalized in normalized
        )

    def _normalize_compare_text(self, text: str) -> str:
        return re.sub(r"\s+", " ", (text or "")).strip().lower()

    def _normalize_thread_label(self, text: str) -> str:
        normalized = unicodedata.normalize("NFKC", text or "").lower()
        normalized = re.sub(r"[-‐‑‒–—―]+", " ", normalized)
        normalized = re.sub(r"[^0-9a-zäöüß\s]", " ", normalized)
        return re.sub(r"\s+", " ", normalized).strip()

    def _clean_linkedin_message_text(self, text: str, author_name: str) -> str:
        cleaned = re.sub(r"\s+", " ", (text or "")).strip()
        if not cleaned:
            return ""
        if author_name:
            pattern = re.compile(rf"{re.escape(author_name)}\s+\d{{1,2}}:\d{{2}}\s*", re.IGNORECASE)
            matches = list(pattern.finditer(cleaned))
            if matches:
                cleaned = cleaned[matches[-1].end() :].strip()
        cleaned = re.sub(
            r"^(HEUTE|GESTERN|MONTAG|DIENSTAG|MITTWOCH|DONNERSTAG|FREITAG|SAMSTAG|SONNTAG)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"^Profil von .*? anzeigen\s+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"^[A-Za-zÄÖÜäöüß .'-]+ hat um \d{1,2}:\d{2} diese Nachrichten gesendet\s+",
            "",
            cleaned,
        )
        normalized = self._normalize_compare_text(cleaned)
        if normalized in {
            "diese nachricht wurde gelöscht.",
            "diese nachricht wurde gelöscht",
            "nachricht gelöscht",
        }:
            return ""
        return cleaned.strip()

    def _thread_selectors(self, platform: str) -> list[str]:
        if platform == BrowserPlatform.LINKEDIN.value:
            return [
                "a[href*='/messaging/thread/']",
                "li a[href*='/messaging/thread/']",
                "[data-view-name*='message'] a[href*='/messaging/thread/']",
            ]
        return [
            "div.styled__UsernameWrapper-sc-5xhq84-10",
            "a[href*='/chat/']",
            "a[href*='/messages/']",
            "a[href*='/dm/']",
        ]

    def _composer_selectors(self, platform: str) -> list[str]:
        if platform == BrowserPlatform.LINKEDIN.value:
            return [
                "div.msg-form__contenteditable[contenteditable='true']",
                "div[contenteditable='true'][role='textbox']",
                "textarea[name='message']",
            ]
        return [
            "textarea[placeholder^='Message ']",
            "textarea.styled__MultiLineInput-sc-1saiqqb-2",
            "textarea",
            "div[contenteditable='true'][role='textbox']",
            "div[contenteditable='true']",
        ]

    def _send_button_selectors(self, platform: str) -> list[str]:
        if platform == BrowserPlatform.LINKEDIN.value:
            return [
                "button.msg-form__send-button",
                "button[aria-label*='Send']",
                "button[aria-label*='Senden']",
            ]
        return [
            "button[aria-label*='Send']",
            "button[aria-label*='send']",
            "button:has-text('Send')",
            "button:has-text('Senden')",
            "button[aria-label*='Send']",
            "button[aria-label*='Senden']",
        ]

    async def _prepare_skool_chat_surface(self, page: Page) -> None:
        current_url = page.url or ""
        if "skool.com" not in current_url:
            await page.goto(self.settings.get_browser_inbox_url(BrowserPlatform.SKOOL.value), wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)

        chat_modal = page.locator("div.styled__ChatContainer-sc-f4viec-0")
        if await chat_modal.count():
            return

        thread_list = page.locator("div.styled__UsernameWrapper-sc-5xhq84-10")
        if await thread_list.count():
            return

        chat_button = page.locator("button.styled__ChatNotificationsIconButton-sc-14ipnak-0").first
        await chat_button.click(timeout=10000)
        await page.wait_for_timeout(1200)

    async def _scroll_linkedin_thread_list(self, page: Page, *, to_top: bool = False) -> bool:
        rows = page.locator("li.msg-conversation-listitem")
        before_count = 0
        with suppress(Exception):
            before_count = await rows.count()

        moved = bool(
            await page.evaluate(
                """toTop => {
                    const candidates = [];
                    const selectors = [
                        '.msg-conversations-container__conversations-list',
                        '.msg-conversations-container__convo-list-container',
                        '.msg-conversations-container__pillar',
                        '.scaffold-finite-scroll__content',
                        '.scaffold-layout__list',
                        'section[aria-label*="Liste der Unterhaltungen"]',
                        'div[aria-label*="Liste der Unterhaltungen"]',
                    ];
                    for (const selector of selectors) {
                        for (const node of document.querySelectorAll(selector)) {
                            candidates.push(node);
                        }
                    }
                    const rows = Array.from(document.querySelectorAll('li.msg-conversation-listitem'));
                    for (const row of rows) {
                        let node = row.parentElement;
                        while (node) {
                            candidates.push(node);
                            node = node.parentElement;
                        }
                    }

                    const seen = new Set();
                    const uniqueCandidates = candidates.filter(node => {
                        if (!node || seen.has(node)) return false;
                        seen.add(node);
                        return true;
                    });

                    const best = uniqueCandidates
                        .map(node => {
                            const style = window.getComputedStyle(node);
                            const overflowY = style.overflowY || '';
                            const score = node.scrollHeight - node.clientHeight;
                            return { node, overflowY, score };
                        })
                        .filter(entry => entry.score > 24 && (/(auto|scroll)/i.test(entry.overflowY) || entry.score > 200))
                        .sort((a, b) => b.score - a.score)[0];

                    if (!best) {
                        return false;
                    }

                    if (toTop) {
                        const changed = best.node.scrollTop !== 0;
                        best.node.scrollTop = 0;
                        return changed;
                    }

                    const before = best.node.scrollTop;
                    best.node.scrollBy(0, Math.max(best.node.clientHeight * 0.9, 520));
                    return best.node.scrollTop > before;
                }""",
                to_top,
            )
        )
        if moved:
            return True

        if to_top:
            return False

        with suppress(Exception):
            if before_count:
                await rows.nth(max(0, before_count - 1)).scroll_into_view_if_needed(timeout=1000)
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(400)
                after_count = await rows.count()
                if after_count > before_count:
                    return True

        with suppress(Exception):
            await page.keyboard.press("PageDown")
            await page.wait_for_timeout(400)
            after_count = await rows.count()
            if after_count > before_count:
                return True

        return False

    async def _open_skool_thread_list(self, page: Page) -> None:
        current_url = page.url or ""
        if "skool.com" not in current_url:
            await page.goto(self.settings.get_browser_inbox_url(BrowserPlatform.SKOOL.value), wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)

        thread_list = page.locator("div.styled__UsernameWrapper-sc-5xhq84-10")
        if await thread_list.count():
            return

        chat_modal = page.locator("div.styled__ChatContainer-sc-f4viec-0")
        if await chat_modal.count():
            with suppress(Exception):
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(400)
            close_button = page.locator("button").filter(has_text="✕").first
            with suppress(Exception):
                await close_button.click(timeout=1000)
                await page.wait_for_timeout(400)

        if await thread_list.count():
            return

        chat_button = page.locator("button.styled__ChatNotificationsIconButton-sc-14ipnak-0").first
        await chat_button.click(timeout=10000)
        await page.wait_for_timeout(1200)

    async def _scroll_skool_thread_list(self, page: Page, *, to_top: bool = False) -> bool:
        return bool(
            await page.evaluate(
                """toTop => {
                    const usernames = Array.from(
                        document.querySelectorAll('div.styled__UsernameWrapper-sc-5xhq84-10')
                    );
                    for (const el of usernames) {
                        let node = el.parentElement;
                        while (node) {
                            const style = window.getComputedStyle(node);
                            const overflowY = style.overflowY || '';
                            if (node.scrollHeight > node.clientHeight + 24 && /(auto|scroll)/i.test(overflowY)) {
                                if (toTop) {
                                    const changed = node.scrollTop !== 0;
                                    node.scrollTop = 0;
                                    return changed;
                                }
                                const before = node.scrollTop;
                                node.scrollBy(0, Math.max(node.clientHeight * 0.85, 320));
                                return node.scrollTop > before;
                            }
                            node = node.parentElement;
                        }
                    }
                    return false;
                }""",
                to_top,
            )
        )

    async def _scan_and_open_skool_thread(self, page: Page, expected_key: str) -> bool:
        for _ in range(80):
            usernames = page.locator("div.styled__UsernameWrapper-sc-5xhq84-10")
            with suppress(Exception):
                count = await usernames.count()
                for idx in range(count):
                    username = usernames.nth(idx)
                    raw_label = await username.inner_text()
                    label = self._normalize_thread_label(raw_label)
                    if expected_key not in {label} and expected_key not in label and label not in expected_key:
                        continue
                    await username.scroll_into_view_if_needed(timeout=1000)
                    await self._click_skool_thread_entry(username)
                    await page.wait_for_timeout(1200)
                    return True
            if not await self._scroll_skool_thread_list(page):
                break
        return False

    async def _scan_and_open_linkedin_thread(self, page: Page, expected_key: str) -> bool:
        for _ in range(12):
            rows = await self._linkedin_thread_rows_for_scan(page)
            for item in rows or []:
                raw_label = str(item.get("text") or "")
                display_name = self._extract_linkedin_row_display_name(raw_label)
                label = self._normalize_thread_label(display_name)
                if not self._linkedin_thread_label_matches(expected_key, label):
                    continue

                target_url = str(item.get("href") or "").strip()
                if target_url:
                    with suppress(Exception):
                        await page.goto(target_url, wait_until="commit", timeout=10000)
                        await page.wait_for_timeout(1200)
                        if await self._linkedin_current_thread_matches(
                            page,
                            expected_key,
                            target_url=target_url,
                        ):
                            return True

                with suppress(Exception):
                    clicked = await page.evaluate(
                        """index => {
                            const row = Array.from(document.querySelectorAll('li.msg-conversation-listitem'))[index];
                            if (!row) return false;
                            const target =
                                row.querySelector("a[href*='/messaging/thread/']") ||
                                row.querySelector('.msg-conversation-listitem__link') ||
                                row.querySelector('[tabindex="0"]') ||
                                row;
                            target.click();
                            return true;
                        }""",
                        int(item.get("index") or 0),
                    )
                    if clicked:
                        await page.wait_for_timeout(1200)
                        if await self._linkedin_current_thread_matches(
                            page,
                            expected_key,
                            target_url=target_url,
                        ):
                            return True
            if not await self._scroll_linkedin_thread_list(page):
                break
        return False

    async def _click_linkedin_thread_row_by_index(self, page: Page, index: int, expected_key: str) -> bool:
        clicked = await page.evaluate(
            """index => {
                const row = Array.from(document.querySelectorAll('li.msg-conversation-listitem'))[index];
                if (!row) return false;
                const target =
                    row.querySelector("a[href*='/messaging/thread/']") ||
                    row.querySelector('.msg-conversation-listitem__link') ||
                    row.querySelector('[tabindex="0"]') ||
                    row;
                target.click();
                return true;
            }""",
            index,
        )
        if not clicked:
            return False
        await page.wait_for_timeout(900)
        return await self._linkedin_current_thread_matches(page, expected_key)

    async def _linkedin_thread_rows_for_scan(self, page: Page) -> list[dict[str, Any]]:
        if hasattr(page, "evaluate"):
            return await page.evaluate(
                """() => Array.from(document.querySelectorAll('li.msg-conversation-listitem'))
                    .map((row, index) => {
                        const text = row.innerText || row.textContent || '';
                        const anchor = row.querySelector("a[href*='/messaging/thread/']");
                        return {
                            index,
                            text,
                            href: anchor ? anchor.href : '',
                        };
                    })"""
            )

        rows = page.locator("li.msg-conversation-listitem")
        count = await rows.count()
        items: list[dict[str, Any]] = []
        for idx in range(count):
            row = rows.nth(idx)
            href = ""
            with suppress(Exception):
                href = (await row.locator("a[href*='/messaging/thread/']").first.get_attribute("href") or "").strip()
            items.append(
                {
                    "index": idx,
                    "text": await row.inner_text(),
                    "href": href,
                }
            )
        return items

    def _extract_linkedin_row_display_name(self, raw_label: str) -> str:
        return next(
            (
                line.strip()
                for line in (raw_label or "").splitlines()
                if line.strip()
                and not re.match(r"^(sie:|you:|aktuelle unterhaltung|current conversation)$", line.strip(), re.I)
            ),
            (raw_label or "").strip(),
        )

    def _linkedin_thread_label_matches(self, expected_key: str, candidate_label: str) -> bool:
        if not expected_key or not candidate_label:
            return False
        if expected_key == candidate_label:
            return True
        return expected_key in candidate_label or candidate_label in expected_key

    async def _linkedin_current_thread_matches(
        self,
        page: Page,
        expected_key: str,
        *,
        target_url: str = "",
    ) -> bool:
        current_name = self._normalize_thread_label(await self._extract_display_name(page, BrowserPlatform.LINKEDIN.value) or "")
        active_label = self._normalize_thread_label(await self._extract_active_linkedin_thread_label(page) or "")
        if self._linkedin_thread_label_matches(expected_key, current_name) or self._linkedin_thread_label_matches(
            expected_key,
            active_label,
        ):
            return True

        current_url = (page.url or "").strip()
        if target_url and not current_name and not active_label:
            expected_path = re.sub(r"^https?://[^/]+", "", target_url)
            current_path = re.sub(r"^https?://[^/]+", "", current_url)
            if expected_path and current_path == expected_path:
                return True
        return False

    async def _click_skool_thread_entry(self, username) -> None:
        with suppress(Exception):
            await username.click(timeout=2000)
            return
        await username.evaluate(
            """el => {
                const target =
                    el.closest('button, a, [role="button"], li') ||
                    el.parentElement ||
                    el;
                target.click();
            }"""
        )

    async def _first_visible_locator(self, page: Page, selectors: list[str]):
        for selector in selectors:
            locator = page.locator(selector)
            with suppress(Exception):
                count = await locator.count()
                for idx in range(min(count, 5)):
                    candidate = locator.nth(idx)
                    if await candidate.is_visible():
                        return candidate
        return None

    async def _has_visible_locator(self, page: Page, selectors: list[str]) -> bool:
        return await self._first_visible_locator(page, selectors) is not None
