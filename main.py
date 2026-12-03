
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from feedgen.feed import FeedGenerator
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

SITE = "https://www.sankei.com"

# 优先新版国际栏目，旧地址作为备用
CATEGORY_URLS = [
    "https://www.sankei.com/world/",
    "https://www.sankei.com/world/newslist/world-n1.html",
]

MAX_ITEMS = 100


def clean_text(value):
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def normalize_url(url):
    url = urljoin(SITE, url)
    parsed = urlparse(url)

    if parsed.netloc not in ("www.sankei.com", "sankei.com"):
        return ""

    # 新版文章链接通常包含 /article/
    if "/article/" not in parsed.path:
        return ""

    return parsed.scheme + "://" + parsed.netloc + parsed.path


def get_article_links(page):
    links = []
    seen = set()

    for category_url in CATEGORY_URLS:
        logging.info("尝试栏目地址：%s", category_url)

        try:
            response = page.goto(
                category_url,
                wait_until="domcontentloaded",
                timeout=60000
            )

            if response:
                logging.info("栏目 HTTP 状态码：%s", response.status)

            page.wait_for_timeout(4000)

            # 滚动页面，加载可能的延迟内容
            for _ in range(5):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(1200)

            html = page.content()
            soup = BeautifulSoup(html, "html.parser")

            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            logging.info("页面标题：%s", title)

            for a in soup.select("a[href]"):
                href = normalize_url(a.get("href", ""))

                if href and href not in seen:
                    seen.add(href)
                    links.append(href)

            logging.info("当前地址累计找到文章链接：%d", len(links))

            if len(links) >= 5:
                break

        except Exception as e:
            logging.warning("栏目访问失败：%s", e)

    return links


def extract_date(soup):
    candidates = [
        soup.select_one('meta[property="article:published_time"]'),
        soup.select_one('meta[name="date"]'),
        soup.select_one('meta[itemprop="datePublished"]'),
        soup.select_one("time[datetime]"),
    ]

    for node in candidates:
        if not node:
            continue

        value = node.get("content") or node.get("datetime") or node.get_text(" ", strip=True)

        try:
            dt = date_parser.parse(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            pass

    return datetime.now(timezone.utc)


def extract_summary(soup):
    # 优先使用网页自身提供的摘要
    selectors = [
        'meta[property="og:description"]',
        'meta[name="description"]',
        'meta[name="twitter:description"]',
    ]

    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            value = clean_text(node.get("content", ""))
            if value and len(value) > 20:
                return value[:1000]

    # 网页没有可用摘要时，再根据正文概括
    body_selectors = [
        ".article-body",
        ".articleBody",
        ".article-text",
        ".articleText",
        ".article__body",
        "#article-body",
        "div[class*='article-body']",
        "div[class*='articleBody']",
        "article",
    ]

    paragraphs = []

    for selector in body_selectors:
        node = soup.select_one(selector)
        if not node:
            continue

        for p in node.select("p"):
            text = clean_text(p.get_text(" ", strip=True))
            if len(text) >= 35:
                paragraphs.append(text)

        if len(paragraphs) >= 2:
            break

    # 去重
    unique = []
    for p in paragraphs:
        if p not in unique:
            unique.append(p)

    if not unique:
        return ""

    # 选取正文不同位置的内容，避免只截取第一句话
    selected = unique[:2]

    if len(unique) >= 4:
        selected.append(unique[len(unique) // 2])

    if len(unique) >= 6:
        selected.append(unique[-1])

    summary = " ".join(selected)
    return summary[:1000]


def extract_article(browser, url):
    page = browser.new_page(
        locale="ja-JP",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    )

    try:
        response = page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=45000
        )

        if response and response.status >= 400:
            logging.warning("文章访问状态码 %s：%s", response.status, url)
            return None

        page.wait_for_timeout(1500)
        soup = BeautifulSoup(page.content(), "html.parser")

        title_node = (
            soup.select_one('meta[property="og:title"]')
            or soup.select_one("h1")
            or soup.select_one("title")
        )

        if not title_node:
            return None

        title = clean_text(
            title_node.get("content") or title_node.get_text(" ", strip=True)
        )

        if not title:
            return None

        summary = extract_summary(soup)

        if not summary:
            logging.warning("没有提取到有效摘要：%s", title)
            return None

        return {
            "title": title,
            "link": url,
            "summary": summary,
            "published": extract_date(soup),
        }

    except Exception as e:
        logging.warning("文章抓取失败 %s：%s", url, e)
        return None

    finally:
        page.close()


def main():
    logging.info("=" * 60)
    logging.info("开始抓取产经新闻国际栏目")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        page = browser.new_page(
            locale="ja-JP",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        )

        links = get_article_links(page)
        page.close()

        logging.info("栏目共找到 %d 个文章链接", len(links))

        if not links:
            browser.close()
            raise RuntimeError(
                "没有找到产经新闻文章链接，请检查栏目页面是否改版或访问受限"
            )

        items = []

        for index, url in enumerate(links[:MAX_ITEMS], 1):
            logging.info("抓取文章 %d/%d：%s", index, min(len(links), MAX_ITEMS), url)

            item = extract_article(browser, url)

            if item:
                items.append(item)

            time.sleep(0.5)

        browser.close()

    if not items:
        raise RuntimeError(
            "找到了文章链接，但没有成功提取到标题和摘要，停止生成空 RSS"
        )

    # 按发布时间排序
    items.sort(key=lambda x: x["published"], reverse=True)

    fg = FeedGenerator()
    fg.id(SITE + "/world/")
    fg.title("産経新聞 国際ニュース")
    fg.link(href="https://www.sankei.com/world/", rel="alternate")
    fg.description("産経新聞の国際ニュース RSS")
    fg.language("ja")

    for item in items:
        entry = fg.add_entry()
        entry.id(item["link"])
        entry.title(item["title"])
        entry.link(href=item["link"])
        entry.description(item["summary"])
        entry.pubDate(item["published"])

    fg.rss_file("feed.xml", pretty=True)

    logging.info("=" * 60)
    logging.info("RSS 生成成功")
    logging.info("最终新闻数量：%d", len(items))
    logging.info("输出文件：feed.xml")


if __name__ == "__main__":
    main()
