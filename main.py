
import re
import time
import logging
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from feedgen.feed import FeedGenerator
from playwright.sync_api import sync_playwright

CATEGORY_URL = "http://www.sankei.com/world/newslist/world-n1.html"
FEED_URL = "https://raw.githubusercontent.com/alcaid77/sankei-world-rss/refs/heads/main/feed.xml"

MAX_ARTICLES = 100

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()

def get_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    links = set()

    for a in soup.select("a[href]"):
        href = urljoin(base_url, a.get("href", ""))
        p = urlparse(href)

        if p.netloc not in ("www.sankei.com", "sankei.com"):
            continue

        if not p.path.startswith("/article/"):
            continue

        if not re.search(r"/article/\d{8}/", p.path):
            continue

        links.add(href.split("?")[0])

    return links

def get_date(soup):
    selectors = [
        'meta[property="article:published_time"]',
        'meta[name="date"]',
        'meta[itemprop="datePublished"]',
        "time[datetime]"
    ]

    for selector in selectors:
        node = soup.select_one(selector)
        if not node:
            continue

        value = node.get("content") or node.get("datetime")

        if value:
            try:
                dt = date_parser.parse(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass

    return datetime.now(timezone.utc)

def extract_article(page, url):
    try:
        response = page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=35000
        )

        if not response or response.status >= 400:
            logging.warning("文章访问失败：%s", url)
            return None

        page.wait_for_timeout(800)
        soup = BeautifulSoup(page.content(), "html.parser")

        title = ""

        for selector in [
            "h1",
            'meta[property="og:title"]',
            'meta[name="twitter:title"]'
        ]:
            node = soup.select_one(selector)

            if node:
                title = clean(
                    node.get("content") or
                    node.get_text(" ", strip=True)
                )
                if title:
                    break

        if not title:
            logging.warning("未找到标题：%s", url)
            return None

        # 优先使用网页原生摘要
        summary = ""

        for selector in [
            'meta[property="og:description"]',
            'meta[name="description"]',
            'meta[name="twitter:description"]'
        ]:
            node = soup.select_one(selector)

            if node:
                value = clean(node.get("content", ""))

                if value and value != title:
                    summary = value
                    break

        # 正文提取
        paragraphs = []

        body_selectors = [
            ".article-body",
            ".articleBody",
            ".article-text",
            ".articleText",
            ".article__body",
            "#article-body",
            "article"
        ]

        for selector in body_selectors:
            node = soup.select_one(selector)

            if not node:
                continue

            found = []

            for p in node.select("p"):
                value = clean(p.get_text(" ", strip=True))

                if len(value) < 25:
                    continue

                if any(x in value for x in [
                    "関連記事",
                    "会員登録",
                    "ログイン",
                    "広告",
                    "この記事をシェア"
                ]):
                    continue

                found.append(value)

            if len(found) >= 2:
                paragraphs = found
                break

        # 无原生摘要时，概括正文多个部分
        if not summary and paragraphs:
            if len(paragraphs) <= 3:
                selected = paragraphs
            else:
                selected = [
                    paragraphs[0],
                    paragraphs[len(paragraphs) // 2],
                    paragraphs[-1]
                ]

            summary = " ".join(selected)

        if not summary:
            summary = title

        summary = summary[:1500]

        item = {
            "title": title,
            "link": url,
            "summary": summary,
            "published": get_date(soup)
        }

        logging.info("成功提取：%s", title)
        return item

    except Exception as e:
        logging.warning("文章抓取失败 %s：%s", url, e)
        return None

def main():
    links = set()
    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox"]
        )

        context = browser.new_context(
            locale="ja-JP",
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 Chrome/131.0.0.0 "
                "Safari/537.36"
            )
        )

        page = context.new_page()

        logging.info("开始抓取产经新闻国际栏目")

        try:
            response = page.goto(
                CATEGORY_URL,
                wait_until="domcontentloaded",
                timeout=45000
            )

            logging.info("栏目实际网址：%s", page.url)

            if response:
                logging.info("栏目 HTTP 状态码：%s", response.status)

            page.wait_for_timeout(2000)

            # 滚动加载
            for i in range(8):
                found = get_links(page.content(), page.url)
                links.update(found)

                page.evaluate(
                    "window.scrollTo(0, document.body.scrollHeight)"
                )

                page.wait_for_timeout(1000)

                logging.info(
                    "加载 %s 次，累计找到 %s 篇文章",
                    i + 1, len(links)
                )

            links.update(get_links(page.content(), page.url))

        except Exception as e:
            logging.warning("栏目读取失败：%s", e)

        logging.info("栏目共找到 %s 个文章链接", len(links))

        for index, url in enumerate(
            list(links)[:MAX_ARTICLES], 1
        ):
            logging.info(
                "处理文章 %s/%s：%s",
                index, min(len(links), MAX_ARTICLES), url
            )

            item = extract_article(page, url)

            if item:
                results.append(item)

            time.sleep(0.4)

        browser.close()

    # 发布时间倒序
    results.sort(
        key=lambda x: x["published"],
        reverse=True
    )

    fg = FeedGenerator()
    fg.title("产经新闻国际 RSS")
    fg.link(href=CATEGORY_URL, rel="alternate")
    fg.link(href=FEED_URL, rel="self")
    fg.description("产经新闻（産経ニュース）国际新闻栏目")
    fg.language("ja")
    fg.id(CATEGORY_URL)

    for item in results:
        entry = fg.add_entry()
        entry.id(item["link"])
        entry.title(item["title"])
        entry.link(href=item["link"])
        entry.description(item["summary"])
        entry.pubDate(item["published"])

    fg.rss_file(
        "feed.xml",
        pretty=True,
        encoding="UTF-8"
    )

    logging.info(
        "RSS 生成完成，共收录 %s 篇新闻",
        len(results)
    )

if __name__ == "__main__":
    main()
