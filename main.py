import asyncio
import hashlib
import re
from datetime import datetime
from urllib.parse import urlparse

from apify import Actor
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

ROWS = 25


def text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def to_date(raw: str):
    try:
        return datetime.strptime(raw, "%d %B %Y").date().isoformat()
    except ValueError:
        return None


def parse(html: str, hotel_id: str, page_num: int) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    cards = soup.select("li.review_list_new_item_block")
    if not cards:
        cards = soup.select('[data-testid="review-card"]')
    if not cards:
        cards = soup.select(".review_list_item, .c-review-block")
    for card in cards:
        review_date, stay_date = "", ""
        for el in card.select("span.c-review-block__date"):
            value = text(el)
            if value.lower().startswith("reviewed"):
                review_date = re.sub(r"^Reviewed:?\s*", "", value, flags=re.I)
            else:
                stay_date = value

        parts = {}
        rows = card.select("div.c-review__row")
        if not rows:
            rows = card.select('[data-testid="review-positive"], [data-testid="review-negative"]')
        for row in rows:
            body = text(row.select_one("span.c-review__body"))
            if not body:
                body = text(row.select_one('[data-testid="review-text"]'))
            if not body:
                continue
            bad = "lalala" in row.get("class", []) or row.select_one(
                ".c-review__prefix--color-red, svg.-iconset-review_poor")
            parts["Disliked" if bad else "Liked"] = body

        user = text(card.select_one("span.bui-avatar-block__title"))
        title = text(card.select_one("h3.c-review-block__title")) or text(
            card.select_one('[data-testid="review-title"]'))
        rating = text(card.select_one("div.bui-review-score__badge")) or text(
            card.select_one('[data-testid="review-score"]'))
        nights = re.search(r"(\d+)\s+night", text(card.select_one("ul.c-review-block__stay-date")))
        if not (title or parts or rating):
            continue

        raw = f"{hotel_id}|{user}|{review_date}|{title}|{parts}"
        results.append({
            "id": hashlib.sha1(raw.encode()).hexdigest()[:16],
            "hotelId": hotel_id,
            "reviewPage": page_num,
            "userName": user,
            "userLocation": text(card.select_one("span.bui-avatar-block__subtitle")),
            "roomInfo": text(card.select_one("div.bui-list__body")),
            "stayDate": stay_date,
            "stayLength": int(nights.group(1)) if nights else None,
            "reviewDate": to_date(review_date) or review_date,
            "reviewTitle": title,
            "rating": rating,
            "reviewTextParts": parts,
            "customData": {},
        })
    return results


async def fetch(browser, proxy_config, url: str) -> str:
    """Tải một trang, tối đa 3 lần, mỗi lần một IP residential mới."""
    html = ""
    for attempt in range(1, 4):
        proxy_url = await proxy_config.new_url()
        u = urlparse(proxy_url)
        context = await browser.new_context(locale="en-GB", proxy={
            "server": f"{u.scheme}://{u.hostname}:{u.port}",
            "username": u.username,
            "password": u.password,
        })
        try:
            page = await context.new_page()
            await page.route("**/*.{png,jpg,jpeg,gif,webp,svg,css,woff,woff2,ttf}",
                             lambda route: route.abort())
            response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_selector("li.review_list_new_item_block",
                                             state="attached", timeout=15000)
            except Exception:
                pass
            html = await page.content()
            if parse(html, "", 0):
                return html
            title = await page.title()
            body = (await page.locator("body").inner_text(timeout=5000))[:500].replace("\n", " ")
            status = response.status if response else "no response"
            Actor.log.warning(
                f"Lần {attempt}: chưa thấy review; HTTP {status}, title={title!r}, "
                f"url={page.url!r}, HTML {len(html)} ký tự, body={body!r}"
            )
        except Exception as e:
            Actor.log.warning(f"Lần {attempt}: {e}")
        finally:
            await context.close()
    return html


async def main():
    async with Actor:
        cfg = await Actor.get_input() or {}
        hotel_url = cfg.get("hotelUrl", "https://www.booking.com/hotel/vn/rex-quang-binh-dong-hoi.html")
        max_reviews = int(cfg.get("maxReviews", 50))
        from_date = cfg.get("fromDate", "2023-01-01")

        cc1, pagename = re.search(r"/hotel/([a-z]{2})/([^/.]+)", hotel_url).groups()
        proxy_config = await Actor.create_proxy_configuration(groups=["RESIDENTIAL"])

        seen, offset, page_num = set(), 0, 1
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            while len(seen) < max_reviews:
                url = ("https://www.booking.com/reviewlist.en-gb.html"
                       f"?cc1={cc1}&pagename={pagename}&rows={ROWS}&offset={offset}&sort=f_recent_desc")
                html = await fetch(browser, proxy_config, url)
                reviews = parse(html, f"{cc1}/{pagename}", page_num)
                new = [r for r in reviews if r["id"] not in seen]
                if not new:
                    await Actor.set_value("DEBUG", html or "no html", content_type="text/html")
                    Actor.log.warning("Không có review mới. Xem file DEBUG trong Key-value store.")
                    break

                keep = [r for r in new if r["reviewDate"] >= from_date][:max_reviews - len(seen)]
                if keep:
                    await Actor.push_data(keep)
                    seen.update(r["id"] for r in keep)
                Actor.log.info(f"Trang {page_num}: tổng {len(seen)} review")
                if any(r["reviewDate"] < from_date for r in new):
                    break
                offset += ROWS
                page_num += 1
            await browser.close()

        if not seen:
            await Actor.fail(status_message="Không lấy được review nào")


asyncio.run(main())
