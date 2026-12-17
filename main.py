import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import local
from urllib.parse import quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, SoupStrainer
from discord_webhook import DiscordEmbed, DiscordWebhook
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()

import bluesky  # noqa: E402
import curator  # noqa: E402  (baca env AREAANIME_* setelah .env dimuat)
import digest  # noqa: E402
import history_store  # noqa: E402
import telegram_channels  # noqa: E402
import x_accounts  # noqa: E402
import x_trends  # noqa: E402
from translator import BATCH_SIZE, GeminiTranslator, TranslationUnavailable  # noqa: E402
from sources import TARGETS, parse_date, parse_rss  # noqa: E402

# --- KONFIGURASI ---
WH_AREAANIME = os.getenv("DISCORD_WEBHOOK_AREAANIME")
WH_DIGEST = os.getenv("DISCORD_WEBHOOK_DIGEST")  # file teks berita baru untuk ChatGPT/Claude
HISTORY_FILE = "history.json"
DIGEST_PREVIEW = "digest-latest.txt"  # salinan lokal file digest saat --dry-run
DRY_RUN = "--dry-run" in sys.argv   # cek hasil tanpa kirim ke Discord & tanpa simpan history
# Berita kategori yang terbit lebih lama dari ini tidak dikirim (0 = tanpa batas), supaya jendela
# sumber yang lebar tidak mengirim ulang berita lama.
NEWS_MAX_AGE_HOURS = float(os.getenv("NEWS_MAX_AGE_HOURS") or 48)
# Berhenti mengirim berita baru setelah sekian menit (0 = tanpa batas), supaya run selesai
# sebelum timeout langkah GitHub Actions (40 menit) dan tidak tercatat gagal.
RUN_TIME_LIMIT_MINUTES = float(os.getenv("RUN_TIME_LIMIT_MINUTES") or 35)

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36',
    'Accept-Language': 'ja,en-US;q=0.9,en;q=0.8,id;q=0.7',
}


def make_session():
    session = requests.Session()
    session.headers.update(HEADERS)
    retry = Retry(total=2, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504],
                  respect_retry_after_header=False)
    session.mount("http://", HTTPAdapter(max_retries=retry))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


SESSION = make_session()
TRANSLATOR = GeminiTranslator()
HTTP_WORKERS = 8
_worker = local()


@contextmanager
def http_pool():
    """Pisahkan cookie dan koneksi tiap worker, tutup setelah semua pekerjaan selesai."""
    with ExitStack() as sessions:
        def init():
            _worker.session = sessions.enter_context(make_session())

        with ThreadPoolExecutor(HTTP_WORKERS, initializer=init) as pool:
            yield pool


def expired(deadline):
    return deadline is not None and time.monotonic() >= deadline


# --- FUNGSI HELPER ---
def load_history():
    return history_store.load(HISTORY_FILE)


def save_history(history):
    history_store.save(HISTORY_FILE, history)


def translation_input(item):
    """(judul, ringkasan) yang dikirim ke penerjemah."""
    title, summary = item['title'], clip(item.get('summary'), 350)
    if is_social(item.get('site') or {}):
        # Teks postingan panjang: kirim baris pertama sebagai judul dan sisanya sebagai ringkasan,
        # supaya model tidak meringkas seluruh postingan menjadi satu judul.
        title, _, rest = title.partition("\n")
        summary = rest.strip()
    return title, summary


def set_translation(item, title_id, summary_id):
    if is_social(item.get('site') or {}):
        title_id, summary_id = (f"{title_id}\n\n{summary_id}" if summary_id else title_id), ""
    item['title_id'], item['summary_id'] = title_id, summary_id


def translate_item(item):
    """Terjemahkan judul + ringkasan dalam satu request, tanpa kirim judul asing saat gagal."""
    if 'title_id' in item:
        return item
    if item.get('_translation_error'):
        raise TranslationUnavailable(item['_translation_error'])
    try:
        set_translation(item, *TRANSLATOR.translate(*translation_input(item), item['lang']))
    except TranslationUnavailable as error:
        item['_translation_error'] = str(error)
        raise
    return item


def translate_ahead(items):
    """Terjemahkan BATCH_SIZE berita berikutnya dalam satu request (jauh lebih cepat & hemat kuota
    daripada satu request per berita). Gagal = dibiarkan; translate_item mencoba satu per satu."""
    todo = [item for item in items if item['lang'] != 'id' and 'title_id' not in item
            and not item.get('_translation_error') and not item.get('_batch_attempted')][:BATCH_SIZE]
    if len(todo) < 2:
        return
    for item in todo:
        item['_batch_attempted'] = True
    try:
        results = TRANSLATOR.translate_many([(*translation_input(item), item['lang']) for item in todo])
    except TranslationUnavailable as error:
        print(f"    Terjemahan batch gagal ({error}); dicoba satu per satu")
        return
    for item, result in zip(todo, results):
        if result:
            set_translation(item, *result)


def is_social(site):
    """Postingan X / Telegram: teks lengkap ada di "title", ditampilkan dengan embed sosial."""
    return 'x' in site or 'telegram' in site


def clip(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def favicon(url):
    return f"https://www.google.com/s2/favicons?domain={url.split('/')[2]}&sz=64"


def fetch_items(site):
    session = getattr(_worker, 'session', SESSION)
    if 'x' in site or 'telegram' in site or 'bsky' in site:
        if 'x' in site:
            items = x_accounts.fetch(session, site, parse_rss)
        elif 'telegram' in site:
            items = telegram_channels.fetch(session, site)
        else:
            items = bluesky.fetch(session, site)
        for item in items:
            # Postingan sudah membawa teks & gambar; halaman x.com / t.me tidak bisa di-scrape.
            item.update(lang=site['lang'], site=site, _enriched=True)
        return items

    response = session.get(site['url'], timeout=20)
    response.raise_for_status()
    if 'rss' in site:
        items = parse_rss(response.content, site['rss'], site['limit'])
    else:
        response.encoding = response.apparent_encoding
        items = site['parser'](BeautifulSoup(response.text, 'html.parser'))[:site['limit']]

    valid = []
    for item in items:
        link = (item.get('link') or '').strip()
        if not link or link.startswith('#') or not (item.get('title') or '').strip():
            continue
        try:
            item['link'] = urljoin(site['url'], link)
            parsed = urlsplit(item['link'])
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
                continue
        except ValueError:
            continue
        img = item.get('img') or ""
        try:
            item['img'] = urljoin(site['url'], img) if img and not img.startswith('data:') else ""
        except ValueError:
            item['img'] = ""
        item['lang'] = site['lang']
        item['site'] = site
        valid.append(item)
    return valid


def fetch_sources(targets, deadline=None):
    """Lakukan paralel antar-host, tetap serial per host (termasuk seluruh akun X)."""
    groups = {}
    results = [[] for _ in targets]
    for index, (site, _) in enumerate(targets):
        try:
            host = urlsplit(site['url']).hostname
        except ValueError:
            print(f"    Sumber #{index + 1}: URL tidak valid")
            continue
        groups.setdefault(host, []).append((index, site))

    def fetch_group(group):
        for index, site in group:
            if expired(deadline):
                return
            label = site.get('rss') or urlsplit(site['url']).hostname
            try:
                results[index] = fetch_items(site) or []
                if not results[index]:
                    print(f"    {label}: tidak ada berita (cek selector?)")
            except Exception as error:
                # URL sumber dan pesan HTTP bisa berisi parameter akses bridge.
                print(f"    {label}: {type(error).__name__}")

    with http_pool() as pool:
        list(pool.map(fetch_group, sorted(groups.values(), key=len, reverse=True)))
    return results


def enrich(item):
    """Ambil ringkasan, gambar resolusi penuh & tanggal terbit dari meta artikel (sekali per berita)."""
    if item.get('_enriched'):
        return item
    item['_enriched'] = True
    try:
        response = getattr(_worker, 'session', SESSION).get(item['link'], timeout=12)
        response.raise_for_status()
        response.encoding = response.apparent_encoding
        html = response.text
        soup = BeautifulSoup(html, 'html.parser', parse_only=SoupStrainer(['meta', 'time']))

        def meta(*names):
            for name in names:
                tag = (soup.find('meta', attrs={'property': name}) or soup.find('meta', attrs={'name': name})
                       or soup.find('meta', attrs={'itemprop': name}))
                if tag and tag.get('content'):
                    return tag['content'].strip()
            return ""

        og_image = meta('og:image', 'twitter:image')
        if og_image.startswith(('http', '//', '/')) and ' ' not in og_image:
            item['img'] = urljoin(item['link'], og_image)
        if not item.get('summary'):
            item['summary'] = meta('og:description', 'description', 'twitter:description')
        if not item.get('published'):
            # Urutan: meta artikel, JSON-LD, lalu <time datetime> pertama (blog Livedoor, Oricon).
            json_ld = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
            time_tag = soup.find('time', attrs={'datetime': True})
            item['published'] = (
                parse_date(meta('article:published_time', 'datePublished', 'pubdate', 'aja:published_date'))
                or (parse_date(json_ld.group(1)) if json_ld else None)
                or (parse_date(time_tag['datetime']) if time_tag else None))
    except Exception as e:
        print(f"    (meta artikel tidak terbaca: {type(e).__name__})")
    return item


def is_stale(item, now=None):
    published = item.get('published')
    if not published or NEWS_MAX_AGE_HOURS <= 0:
        return False
    return published < (now or datetime.now(timezone.utc)) - timedelta(hours=NEWS_MAX_AGE_HOURS)


def send_webhook(url, embed, username=None, extra_images=(), files=()):
    """Kirim embed. extra_images (maks. 3) tampil sebagai galeri: Discord menggabungkan embed
    dengan url yang sama menjadi satu postingan berisi beberapa gambar. files = [(nama, bytes)]
    dilampirkan sebagai file."""
    if DRY_RUN:
        gallery = f" (+{len(extra_images[:3])} gambar)" if extra_images else ""
        attached = f" (+file {', '.join(name for name, _ in files)})" if files else ""
        print(f"    [DRY-RUN] {embed.title}{gallery}{attached}")
        return True
    webhook = DiscordWebhook(url=url, username=username, rate_limit_retry=False, timeout=60 if files else 20)
    webhook.add_embed(embed)
    for name, content in files:
        webhook.add_file(file=content, filename=name)
    if embed.url:
        for image in extra_images[:3]:
            extra = DiscordEmbed(url=embed.url)
            extra.set_image(url=image)
            webhook.add_embed(extra)
    try:
        for attempt in range(3):
            # Panggilan transport menghindari retry 429 tanpa batas milik library.
            with webhook.api_post_request() as response:
                if response.status_code in (200, 204):
                    return True
                if attempt < 2 and response.status_code == 400 and webhook.embeds[0].get('image'):
                    print("    Gagal kirim (400). Mencoba kirim tanpa gambar...")
                    webhook.embeds = webhook.embeds[:1]
                    webhook.embeds[0].pop('image')
                    continue
                if attempt < 2 and response.status_code == 429:
                    delay = float(response.json().get('retry_after', 1))
                    if 0 <= delay <= 30:
                        print(f"    Discord rate limit, tunggu {delay:g} detik...")
                        time.sleep(delay + 0.15)
                        continue
                print(f"    Webhook gagal ({response.status_code}); akan dicoba pada run berikutnya.")
                return False
    except Exception as err:
        # Pesan exception requests dapat memuat token URL webhook.
        print(f"    Webhook error ({type(err).__name__}); akan dicoba pada run berikutnya.")
    return False


def build_digest_embed(ranked, filename):
    top = "\n".join(f"`{score:g}/10` [{clip(item['title'].split(chr(10))[0], 90)}]({item['link']}) · {item['source']}"
                    for item, score, *_ in ranked[:5])
    embed = DiscordEmbed(
        title=f"🧠 Digest {len(ranked)} berita baru untuk ChatGPT/Claude",
        description=clip(f"Unduh **{filename}**, lalu kirim ke ChatGPT/Claude dengan pesan:\n"
                         "> Baca file ini dan kerjakan bagian \"Tugas untukmu\".\n\n"
                         f"**Skor awal tertinggi (heuristik bot):**\n{top}", 4000),
        color="7c4dff",
    )
    embed.set_footer(text="Digest otomatis • Bot Berita")
    embed.set_timestamp()
    return embed


def enrich_many(items, pool, deadline):
    def process(item):
        if not expired(deadline):
            enrich(item)

    todo = (item for item in items if not item.get('_enriched') and not is_stale(item))
    list(pool.map(process, todo))


def run_digest(history, all_items, trends, deadline=None):
    """Gabungkan antrean lintas run dengan berita saat ini, lalu kirim satu file."""
    print("--> Digest untuk ChatGPT/Claude")
    now = datetime.now(timezone.utc)
    last = history["digest_last"]
    due = not last or now - datetime.fromisoformat(last) >= timedelta(hours=digest.INTERVAL_HOURS)
    seen = set(history["digest_seen"])
    by_link = {entry["link"]: digest.restore(entry) for entry in history["digest_pending"]
               if entry["link"] not in seen}
    current = {}
    for item in all_items:
        if item['link'] not in seen:
            current.setdefault(item['link'], item)
    for link, item in current.items():
        if link in by_link:
            for field in ("summary", "published"):
                if not item.get(field) and by_link[link].get(field):
                    item[field] = by_link[link][field]
        by_link[link] = item

    def checkpoint():
        pending = [digest.snapshot(item) for item in by_link.values()]
        if len(pending) > history_store.DIGEST_PENDING_LIMIT:
            print("    Antrean digest penuh, hanya berita terakhir yang disimpan.")
        history["digest_pending"] = pending[-history_store.DIGEST_PENDING_LIMIT:]
        if not DRY_RUN:
            save_history(history)

    def drop_stale():
        stale = [link for link, item in by_link.items() if is_stale(item)]
        history["digest_seen"].extend(stale)
        for link in stale:
            del by_link[link]

    def ready():
        return bool(by_link) and (due or len(by_link) >= digest.MIN_ITEMS) and not expired(deadline)

    drop_stale()
    if ready():
        with http_pool() as pool:
            enrich_many(by_link.values(), pool, deadline)
        drop_stale()
    if not ready():
        print(f"    {len(by_link)} berita menunggu digest.")
        checkpoint()
        return

    # Simpan sebelum pengiriman agar antrean selamat jika proses terputus.
    checkpoint()
    context = [item for item in all_items if not is_stale(item)]
    context.extend(item for link, item in by_link.items() if link not in current)
    ranked = digest.rank(by_link.values(), context, trends)[:max(1, digest.MAX_ITEMS)]
    if ranked:
        cutoff = now - timedelta(hours=curator.RECENT_HOURS)
        recent = [p['title'] for p in history["areaanime_posts"] if datetime.fromisoformat(p['ts']) >= cutoff]
        text = digest.build(ranked, trends, recent[-30:], now)
        filename = f"digest-{now.astimezone(digest.WIB):%Y%m%d-%H%M}.txt"
        print(f"    {len(ranked)} berita masuk digest ({len(text.encode('utf-8')) // 1024} KB)")
        if DRY_RUN:
            Path(DIGEST_PREVIEW).write_text(text, encoding="utf-8")
            print(f"    [DRY-RUN] isi digest disimpan ke {DIGEST_PREVIEW}")
        if expired(deadline):
            return
        if not send_webhook(WH_DIGEST, build_digest_embed(ranked, filename), username="Digest Berita",
                            files=[(filename, text.encode("utf-8"))]):
            return  # coba lagi run berikutnya dengan berita yang sama
        history["digest_last"] = now.isoformat(timespec="seconds")
    for item, *_ in ranked:
        history["digest_seen"].append(item["link"])
        del by_link[item["link"]]
    checkpoint()


# --- TAMPILAN EMBED ---
def gallery(item):
    """Gambar tambahan selain gambar utama, untuk send_webhook(extra_images=...)."""
    return [url for url in item.get('images') or [] if url != item.get('img')]


# platform: (nama di footer, situs untuk ikon, label tombol link)
PLATFORMS = {
    "x": ("X (Twitter)", "https://x.com/", "X"),
    "telegram": ("Telegram", "https://t.me/", "Telegram"),
}


def build_social_embed(item):
    """Embed postingan X / Telegram: teks terjemahan lengkap + teks asli."""
    site = item['site']
    platform = "x" if 'x' in site else "telegram"
    footer, platform_home, label = PLATFORMS[platform]
    translate_item(item)
    text, original = item['title_id'], item['title']
    handle = item['source'].removeprefix('X ') if platform == "x" else f"t.me/{site['telegram']}"

    # Baris pertama jadi judul embed, sisanya deskripsi (supaya teks tidak tampil dua kali).
    first, _, rest = text.partition("\n")
    if len(first) > 250:
        first, rest = handle, text
    parts = []
    if site.get('leak'):
        parts.append("⚠️ *Bocoran (leak): belum tentu resmi dan bisa berisi spoiler.*")
    links = [f"👉 **[Lihat postingan di {label}]({item['link']})**"]
    if item.get('x_link'):
        links.append(f"🐦 [Postingan X]({item['x_link']})")
    link_line = " · ".join(links)
    # Sisakan ruang untuk tautan dan peringatan, termasuk saat kutipan punya banyak baris.
    budget = 4096 - len(link_line) - sum(len(p) + 2 for p in parts)
    if rest.strip() and budget > 2:
        parts.append(clip(rest, min(3000, budget - 2)))
        budget -= len(parts[-1]) + 2
    if text != original and budget > 12:
        parts.append(clip("> 📝 " + original.replace("\n", "\n> "), min(700, budget - 2)))
    if len(link_line) <= 4096 - sum(len(p) + 2 for p in parts):
        parts.append(link_line)

    embed = DiscordEmbed(
        title=clip(f"{site.get('emoji', '🐦')} {first or handle}", 256),
        description="\n\n".join(parts),
        color=site.get('color', '1d9bf0'),
        url=item['link'],
    )
    embed.set_author(name=clip(f"{item.get('author_name') or handle} ({handle})", 256), url=site.get('home'),
                     icon_url=item.get('author_avatar') or favicon(platform_home))
    embed.set_footer(text=f"{footer} • Bot Berita", icon_url=favicon(platform_home))
    if item.get('published'):
        embed.set_timestamp(item['published'].timestamp())
    else:
        embed.set_timestamp()
    if item.get('img'):
        embed.set_image(url=item['img'])
    return embed


def build_news_embed(item):
    if is_social(item['site']):
        return build_social_embed(item)
    site = item['site']
    home = site.get('home', site['url'])
    icon = favicon(home)

    translate_item(item)
    title, summary = item['title_id'], item['summary_id']

    parts = []
    if summary:
        parts.append(clip(summary, 600))
    if title != item['title']:
        parts.append(f"> 📝 *{clip(item['title'], 250)}*")
    parts.append(f"👉 **[Baca selengkapnya]({item['link']})**")

    embed = DiscordEmbed(
        title=clip(f"{site.get('emoji', '📰')} {title}", 256),
        description="\n\n".join(parts),
        color=site.get('color', '03b2f8'),
        url=item['link'],
    )
    embed.set_author(name=item['source'], url=home, icon_url=icon)
    embed.set_footer(text=f"{item['source']} • Bot Berita", icon_url=icon)
    embed.set_timestamp()
    if item.get('img'):
        embed.set_image(url=item['img'])
    return embed


def highlight(headline):
    """Bagian [di dalam kurung siku] = highlight kuning di feed → tampilkan tebal di Discord."""
    return headline.replace('[', '**').replace(']', '**')


def build_areaanime_embed(item, info):
    translate_item(item)
    title_id, summary = item['title_id'], item['summary_id']
    score = info['score']

    lines = []
    if (item.get('site') or {}).get('leak'):
        lines.append("⚠️ **Bocoran belum resmi.** Tunggu konfirmasi sebelum memublikasikan.")
    if info.get('headline'):
        lines.append(f"**✍️ Saran judul feed**\n`{clip(info['tag'], 80)}`\n> {clip(highlight(info['headline']), 600)}")
    if summary:
        lines.append(f"**📰 Ringkasan**\n{clip(summary, 600)}")
    if title_id != item['title']:
        lines.append(f"> 📝 *{clip(item['title'], 250)}*")
    lines.append(f"👉 **[Buka sumber berita]({item['link']})**")

    color = "ff1744" if score >= 9 else "ff6d00" if score >= 8 else "ffc400"
    embed = DiscordEmbed(
        title=clip(f"🔥 {title_id}", 256),
        description="\n\n".join(lines),
        color=color,
        url=item['link'],
    )
    embed.set_author(name=f"Areaanime Radar • Potensi viral {score:g}/10", icon_url=favicon(item['link']))
    embed.add_embed_field(name="💡 Kenapa berpotensi viral", value=clip(info['reason'], 1024), inline=False)
    embed.add_embed_field(name="📡 Diliput", value=f"{item.get('_coverage', 1)} media", inline=True)
    embed.add_embed_field(name="🏷️ Sumber", value=item['source'], inline=True)
    if info.get('x'):
        trends = ", ".join(f"[{t['term']}]({x_search(t['term'])}) ({t['region']} #{t['rank']})" for t in info['x'])
        embed.add_embed_field(name="🐦 Trending di X", value=clip(trends, 1024), inline=False)
    embed.set_footer(text=f"Dikurasi otomatis ({info['mode']}) • Bot Berita")
    embed.set_timestamp()
    if item.get('img'):
        embed.set_image(url=item['img'])
    return embed


def x_search(term):
    return f"https://x.com/search?q={quote(term)}"


def build_x_watch_embed(watch):
    lines = [f"**[{w['term']}]({x_search(w['term'])})** · X {w['region']} #{w['rank']}\n`{w['tag']}` {w['reason']}"
             for w in watch]
    embed = DiscordEmbed(
        title="📈 Lagi trending di X, belum ada beritanya",
        description=clip("\n\n".join(lines), 4000),
        color="1d9bf0",
    )
    embed.set_author(name="Areaanime Radar • Trending X")
    embed.set_footer(text="Cek dulu konteksnya di X sebelum diposting • Bot Berita")
    embed.set_timestamp()
    return embed


def record_area_post(history, link, key, title):
    history["areaanime_posts"].append({
        "link": link, "key": key, "title": title,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    if not DRY_RUN:
        save_history(history)


# --- MAIN LOOP ---
def mark_sent(history, sent, link):
    sent.add(link)
    history["sent"].append(link)
    if not DRY_RUN:
        save_history(history)


def deliver_categories(queue, history, sent, pool, deadline):
    """Batasi pekerjaan di muka agar kiriman pertama tidak menunggu seluruh antrean."""
    for start in range(0, len(queue), BATCH_SIZE):
        if expired(deadline):
            print("Batas waktu tercapai, sisa berita ditunda.")
            return
        batch = queue[start:start + BATCH_SIZE]
        enrich_many((item for _, item in batch), pool, deadline)
        if expired(deadline):
            return
        translate_ahead([item for _, item in batch if not is_stale(item)])
        for webhook_url, item in batch:
            if expired(deadline):
                return
            if is_stale(item):
                # Tidak ada kiriman eksternal, simpan bersama checkpoint berikutnya.
                sent.add(item['link'])
                history["sent"].append(item['link'])
                continue
            print(f"    [NEW] {item['source']}: {item['title'][:40]}...")
            try:
                embed = build_news_embed(item)
            except TranslationUnavailable as error:
                print(f"    Berita ditunda: {error}")
                continue
            if expired(deadline):
                return
            if send_webhook(webhook_url, embed, extra_images=gallery(item)):
                mark_sent(history, sent, item['link'])
            if not DRY_RUN:
                time.sleep(1.5)


def main():
    print("Memulai pengecekan multi-website..." + (" (DRY-RUN)" if DRY_RUN else ""))
    deadline = time.monotonic() + RUN_TIME_LIMIT_MINUTES * 60 if RUN_TIME_LIMIT_MINUTES > 0 else None
    if not TRANSLATOR.api_key:
        print("GEMINI_API_KEY belum diatur; berita asing ditunda, berita Indonesia tetap dikirim.")
    history = load_history()
    sent = set(history["sent"])
    all_items = []
    category_batches = []

    # 1. Ambil semua sumber dahulu, supaya Areaanime tidak menunggu seluruh kiriman kategori.
    active = []
    for site in TARGETS:
        # Sumber radar (channel None) hanya dipakai kurasi Areaanime & digest
        webhook_url = os.getenv(f"DISCORD_WEBHOOK_{site['channel']}") if site['channel'] else None
        if not webhook_url and not (WH_AREAANIME or WH_DIGEST):
            continue
        active.append((site, webhook_url))

    started = time.perf_counter()
    results = fetch_sources(active, deadline)
    print(f"    {sum(bool(batch) for batch in results)}/{len(active)} sumber berisi berita "
          f"dalam {time.perf_counter() - started:.1f} detik")
    for (site, webhook_url), items in zip(active, results):
        all_items.extend(items)
        if webhook_url:
            category_batches.append((webhook_url, items, bool(site.get('leak'))))

    trends = []
    if (WH_AREAANIME or WH_DIGEST) and not expired(deadline):
        trends = x_trends.fetch(SESSION)
        print(f"    {len(trends)} topik trending X terbaca")

    # 2. Kurasi berita berpotensi viral untuk channel Areaanime
    if WH_AREAANIME and not expired(deadline):
        print("--> Kurasi Areaanime")
        seen = set(history["areaanime_seen"])
        candidates, links = [], set()
        for item in all_items:
            if item['link'] not in seen and item['link'] not in links:
                links.add(item['link'])
                candidates.append(item)

        picks, watch = curator.select(candidates, all_items, history["areaanime_posts"], trends)
        if not picks:
            print(f"    Tidak ada berita yang cukup menarik dari {len(candidates)} kandidat.")
        # Kandidat yang tidak dipilih sudah selesai dinilai. Pilihan tetap bisa dicoba ulang
        # jika pengiriman gagal atau proses berhenti sebelum sempat mengirimnya.
        selected = {item['link'] for item, _ in picks}
        history["areaanime_seen"].extend(c['link'] for c in candidates
                                         if c['link'] not in selected and not c.get('_deferred'))
        if not DRY_RUN:
            save_history(history)
        for item, info in picks:
            if expired(deadline):
                break
            enrich(item)
            if not curator.is_recent(item):
                history["areaanime_seen"].append(item['link'])
                continue
            if expired(deadline):
                break
            print(f"    [AREAANIME {info['score']:g}/10] {item['source']}: {item['title'][:40]}...")
            try:
                embed = build_areaanime_embed(item, info)
            except TranslationUnavailable as error:
                print(f"    Areaanime ditunda: {error}")
                continue
            if expired(deadline):
                break
            if send_webhook(WH_AREAANIME, embed, username="Areaanime Radar", extra_images=gallery(item)):
                history["areaanime_seen"].append(item['link'])
                record_area_post(history, item['link'], info['key'], item['title'])
            if not DRY_RUN:
                time.sleep(1.5)

        if watch and not expired(deadline):
            print(f"    [AREAANIME X] {', '.join(w['term'] for w in watch)}")
            if send_webhook(WH_AREAANIME, build_x_watch_embed(watch), username="Areaanime Radar"):
                for w in watch:
                    record_area_post(history, x_search(w['term']), w['key'], w['term'])
            if not DRY_RUN:
                time.sleep(1.5)

    # 2b. File digest untuk ChatGPT/Claude: semua berita baru beserta konteksnya
    if WH_DIGEST:
        run_digest(history, all_items, trends, deadline)

    # 3. Kirim kategori dari yang paling lama, simpan segera setelah setiap kiriman berhasil.
    #    Bocoran paling cepat basi, jadi channel LEAKS dikirim lebih dulu.
    category_batches.sort(key=lambda batch: not batch[2])
    queue = []
    queued = set(sent)
    for url, items, _ in category_batches:
        for item in reversed(items):
            if item['link'] not in queued:
                queued.add(item['link'])
                queue.append((url, item))
    with http_pool() as pool:
        deliver_categories(queue, history, sent, pool, deadline)

    if DRY_RUN:
        print("DRY-RUN: history tidak disimpan.")
    else:
        save_history(history)
    print("Selesai pengecekan semua web.")


if __name__ == "__main__":
    main()
