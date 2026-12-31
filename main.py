import asyncio
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from apify import Actor
from playwright.async_api import async_playwright

LIMIT = 25
READ_ALL = ('[data-testid="fr-read-all-reviews"], [data-testid="read-all-actionable"], '
            '[data-testid="review-score-read-all"]')


def to_row(card: dict, hotel_id: str, page_num: int) -> dict:
    guest = card.get("guestDetails") or {}
    stay = card.get("bookingDetails") or {}
    body = card.get("textDetails") or {}
    ts = card.get("reviewedDate")
    parts = {}
    if body.get("positiveText"):
        parts["Liked"] = body["positiveText"]
    if body.get("negativeText"):
        parts["Disliked"] = body["negativeText"]
    return {
        "id": card.get("reviewUrl"),
        "hotelId": hotel_id,
        "reviewPage": page_num,
        "userName": guest.get("username"),
        "userLocation": guest.get("countryName"),
        "roomInfo": (stay.get("roomType") or {}).get("name"),
        "stayDate": stay.get("checkinDate"),
        "stayLength": stay.get("numNights"),
        "reviewDate": datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts else "",
        "reviewTitle": body.get("title"),
        "rating": card.get("reviewScore"),
        "reviewTextParts": parts,
        "customData": {},
    }


async def capture_request(browser, proxy_config, hotel_url: str, session: str):
    """Mở trang khách sạn, bắt lại request ReviewList mà trang tự gửi."""
    u = urlparse(await proxy_config.new_url(session_id=session))
    context = await browser.new_context(locale="en-GB", viewport={"width": 1366, "height": 900}, proxy={
        "server": f"{u.scheme}://{u.hostname}:{u.port}",
        "username": u.username,
        "password": u.password,
    })
    page = await context.new_page()
    async def block_heavy(route):
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", block_heavy)
    found, operations = [], set()

    def on_request(req):
        if "/dml/graphql" not in req.url:
            return
        body = req.post_data or ""
        operations.update(re.findall(r'"operationName":\s*"(\w+)"', body))
        if '"ReviewList"' in body:
            found.append(req)

    page.on("request", on_request)
    try:
        await page.goto(hotel_url + "#tab-reviews", wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        Actor.log.warning(f"Lỗi khi mở trang: {e}")

    # Chờ tối đa khoảng 60 giây; bấm nút lại nếu request chưa xuất hiện
    for second in range(60):
        if found:
            break
        if second in (8, 25, 42):
            try:
                await page.locator(READ_ALL).first.click(timeout=5000)
            except Exception as e:
                Actor.log.info(f"Bấm nút review: {str(e).splitlines()[0]}")
        await page.wait_for_timeout(1000)

    if not found:
        Actor.log.warning(f"Các request GraphQL đã thấy: {sorted(operations)}")

    if found:
        return context, page, found[-1]

    try:
        Actor.log.warning(f"Không bắt được ReviewList. TITLE: {await page.title()} | URL: {page.url}")
        await Actor.set_value("DEBUG", await page.content(), content_type="text/html")
    except Exception as e:
        Actor.log.warning(f"Không lưu được DEBUG: {e}")
    await context.close()
    return None


async def main():
    async with Actor:
        cfg = await Actor.get_input() or {}
        hotel_url = cfg.get("hotelUrl", "https://www.booking.com/hotel/vn/rex-quang-binh-dong-hoi.html")
        max_reviews = int(cfg.get("maxReviews", 50))
        from_date = cfg.get("fromDate", "2023-01-01")
        hotel_id = "/".join(re.search(r"/hotel/([a-z]{2})/([^/.]+)", hotel_url).groups())
        proxy_config = await Actor.create_proxy_configuration(groups=["RESIDENTIAL"])

        seen = set()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            captured = None
            for attempt in range(1, 4):
                captured = await capture_request(browser, proxy_config, hotel_url, f"s{attempt}")
                if captured:
                    break
            if not captured:
                await Actor.fail(status_message="Không bắt được request ReviewList")
                return

            _, page, req = captured
            payload = json.loads(req.post_data)
            headers = {k: v for k, v in (await req.all_headers()).items()
                       if k == "content-type" or k.startswith(("x-", "apollographql"))}

            skip, page_num = 0, 1
            while len(seen) < max_reviews:
                payload["variables"]["input"].update(skip=skip, limit=LIMIT, sorter="NEWEST_FIRST")
                result = await page.evaluate(
                    """async ([url, headers, body]) => {
                        const r = await fetch(url, {method: "POST", headers, body, credentials: "include"});
                        return {status: r.status, text: await r.text()};
                    }""",
                    [req.url, headers, json.dumps(payload)])
                try:
                    data = json.loads(result["text"])["data"]["reviewListFrontend"]
                    cards = data["reviewCard"]
                except (ValueError, KeyError, TypeError):
                    Actor.log.warning(f"Phản hồi lạ (HTTP {result['status']}): {result['text'][:500]}")
                    break
                if page_num == 1 and cards:
                    await Actor.set_value("SAMPLE", cards[0])
                    Actor.log.info(f"Booking báo có {data.get('reviewsCount')} review")

                rows = [to_row(c, hotel_id, page_num) for c in cards]
                new = [r for r in rows if r["id"] not in seen]
                if not new:
                    break
                keep = [r for r in new if r["reviewDate"] >= from_date][:max_reviews - len(seen)]
                if keep:
                    await Actor.push_data(keep)
                    seen.update(r["id"] for r in keep)
                Actor.log.info(f"Trang {page_num}: tổng {len(seen)} review")
                if any(r["reviewDate"] < from_date for r in new):
                    break
                skip += LIMIT
                page_num += 1
                await page.wait_for_timeout(1500)
            await browser.close()

        if not seen:
            await Actor.fail(status_message="Không lấy được review nào")


asyncio.run(main())