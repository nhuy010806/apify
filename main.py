import asyncio
import csv
import io
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from apify import Actor
from playwright.async_api import async_playwright

LIMIT = 25
READ_ALL = ('[data-testid="fr-read-all-reviews"], [data-testid="read-all-actionable"], '
            '[data-testid="review-score-read-all"]')


COLUMNS = [
    "likedText", "dislikedText", "reviewTitle", "travelerType", "userLocation", "userName",
    "userAvatar", "rating", "propertyResponse", "checkInDate", "checkOutDate", "reviewDate",
    "images", "id", "roomInfo", "numberOfNights", "reviewLanguage", "stayRoomId",
    "helpfulVotes", "totalCategoryReviews", "hotelRatingScores", "hotelId",
    "reviewsScoreFilter", "reviewPage", "startUrl", "hotelRatingLabel", "hotelRating",
    "hotelReviews",
]


# Nhãn theo điểm, dùng khi khách không viết tiêu đề
SCORE_LABELS = {1: "Bad", 2: "Very poor", 3: "Poor", 4: "Disappointing", 5: "Passable",
                6: "Pleasant", 7: "Good", 8: "Very good", 9: "Superb", 10: "Exceptional"}


def clean_score(value):
    """Ghi 9.0 thành 9 như file mẫu."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def photo_urls(card: dict) -> list:
    urls = []
    for photo in card.get("photos") or []:
        sizes = photo.get("urls") or []
        if sizes:
            url = sizes[-1].get("url") or ""
            url = re.sub(r"/(square|max)[0-9x]+/", "/max1280x900/", url)
            urls.append("https://cf.bstatic.com" + url if url.startswith("/") else url)
    return urls


def to_row(card: dict, info: dict, page_num: int) -> dict:
    guest = card.get("guestDetails") or {}
    stay = card.get("bookingDetails") or {}
    body = card.get("textDetails") or {}
    room = stay.get("roomType") or {}
    ts = card.get("reviewedDate")
    return {
        "likedText": body.get("positiveText"),
        "dislikedText": body.get("negativeText"),
        "reviewTitle": body.get("title") or SCORE_LABELS.get(clean_score(card.get("reviewScore"))),
        "travelerType": (guest.get("guestTypeTranslation") or stay.get("customerType") or "")
                        .replace("Solo traveller", "Solo traveler"),
        "userLocation": guest.get("countryName"),
        "userName": guest.get("username"),
        "userAvatar": guest.get("avatarUrl"),
        "rating": clean_score(card.get("reviewScore")),
        "propertyResponse": (card.get("partnerReply") or {}).get("reply"),
        "checkInDate": stay.get("checkinDate"),
        "checkOutDate": stay.get("checkoutDate"),
        "reviewDate": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") if ts else "",
        "images": str(photo_urls(card)),
        "id": card.get("reviewUrl"),
        "roomInfo": room.get("name"),
        "numberOfNights": stay.get("numNights"),
        "reviewLanguage": body.get("lang"),
        "stayRoomId": stay.get("roomId") or room.get("id"),
        "helpfulVotes": float(card.get("helpfulVotesCount") or 0),
        "reviewPage": page_num,
        **info,
    }


def to_csv(rows: list) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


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
        max_reviews = int(cfg.get("maxReviews", 3000))
        from_date = cfg.get("fromDate", "2023-01-01")
        start_url = hotel_url.strip()  # giữ link gốc cho cột startUrl
        # Bỏ mã ngôn ngữ và phần đuôi theo dõi trong link
        hotel_url = re.sub(r"(\.[a-z]{2}(-[a-z]{2})?)?\.html.*$", ".html", hotel_url.strip())
        hotel_id = "/".join(re.search(r"/hotel/([a-z]{2})/([^/.]+)", hotel_url).groups())
        proxy_config = await Actor.create_proxy_configuration(groups=["RESIDENTIAL"])

        seen, all_rows = set(), []
        visited = set()  # mọi review đã đọc, kể cả review bị bỏ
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

            page_rating = None
            for block in await page.locator('script[type="application/ld+json"]').all_text_contents():
                match = re.search(r'"ratingValue"\s*:\s*"?([\d.]+)', block)
                if match:
                    page_rating = match.group(1)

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

                scores = [{"name": x.get("translation"), "codeName": x.get("name"), "score": x.get("value")}
                          for x in data.get("ratingScores") or []]
                info = {
                    "totalCategoryReviews": data.get("reviewsCount"),
                    "hotelRatingScores": str(scores),
                    "hotelId": payload["variables"]["input"].get("hotelId") or hotel_id,
                    "reviewsScoreFilter": "ALL",
                    "startUrl": start_url,
                    "hotelRatingLabel": None,
                    "hotelRating": page_rating,
                    "hotelReviews": data.get("reviewsCount"),
                }
                rows = [to_row(c, info, page_num) for c in cards]
                new = [r for r in rows if r["id"] not in visited]
                if not new:
                    break
                visited.update(r["id"] for r in new)
                # Bỏ review không có cả phần khen lẫn phần chê
                keep = [r for r in new
                        if r["reviewDate"] >= from_date
                        and ((r["likedText"] or "").strip() or (r["dislikedText"] or "").strip())
                        ][:max_reviews - len(seen)]
                if keep:
                    await Actor.push_data(keep)
                    all_rows.extend(keep)
                    await Actor.set_value("REVIEWS.csv", to_csv(all_rows), content_type="text/csv")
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