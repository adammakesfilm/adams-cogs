import asyncio
import re
import urllib.parse

import discord
from redbot.core import commands

# Query params kept on YouTube links. Everything else is dropped.
YOUTUBE_KEEP_PARAMS = {"v", "t", "list", "index", "start", "end"}

# Hostnames treated as YouTube links for query-param cleaning.
YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "music.youtube.com", "youtu.be",
}

# Params stripped from every site, regardless of domain.
GENERIC_STRIP_KEYS = {"fbclid", "gclid", "msclkid", "ttclid", "mc_eid", "gbraid", "wbraid"}
GENERIC_STRIP_PREFIXES = ("utm_",)

# Params stripped only on specific platforms. Matched against the domain and its subdomains.
SITE_STRIP_KEYS = {
    "instagram.com": {"igshid", "igsh"},
    "reddit.com": {"share_id", "rdt", "rdt_cid", "ref", "ref_source"},
    "tiktok.com": {"_r", "_t", "is_from_webapp", "sender_device", "share_app_id", "u_code"},
    "spotify.com": {"si", "context"},
    "x.com": {"s", "t"},          # On X, "t" is a share ID. Not stripped on YouTube.
    "twitter.com": {"s", "t"},
}

# Amazon uses many TLDs (amazon.com, amazon.co.uk, ...), so it's matched separately.
AMAZON_STRIP_KEYS = {
    "crid", "sprefix", "qid", "sr", "dib", "dib_tag",
    "content-id", "th", "smid",
}
AMAZON_STRIP_PREFIXES = ("pf_rd_", "pd_rd_", "asc_")

# ---------------------------------------------------------------------------
# Domain swaps for embed-friendly sites
# ---------------------------------------------------------------------------

DOMAIN_MAP = {
    "twitter.com": "fxtwitter.com",
    "www.twitter.com": "fxtwitter.com",
    "x.com": "fxtwitter.com",
    "www.x.com": "fxtwitter.com",
    "instagram.com": "kkinstagram.com",
    "www.instagram.com": "kkinstagram.com",
    "facebook.com": "facebed.com",
    "www.facebook.com": "facebed.com",
    "tumblr.com": "fxtumblr.com",
    "www.tumblr.com": "fxtumblr.com",
    "reddit.com": "vxreddit.com",
    "www.reddit.com": "vxreddit.com",
    "deviantart.com": "fxdeviantart.com",
    "www.deviantart.com": "fxdeviantart.com",
    "pixiv.net": "phixiv.net",
    "www.pixiv.net": "phixiv.net",
    "tiktok.com": "tnktok.com",
    "www.tiktok.com": "tnktok.com",
    "vm.tiktok.com": "tnktok.com",
    "vt.tiktok.com": "tnktok.com",
}

# ---------------------------------------------------------------------------

# Matches http:// or https:// URLs and stops at whitespace, < and >.
URL_REGEX = re.compile(r"https?://[^\s<>]+")

# Punctuation that often trails a URL in prose and should not be part of it.
TRAILING_PUNCT = ".,;:!?)]}'\""


# Forwarded messages keep their text in message_snapshots, not message.content.
def _get_message_text(message: discord.Message) -> str:
    """Return the message text, including text from forwarded messages."""
    parts = [message.content]
    for snapshot in getattr(message, "message_snapshots", None) or []:
        parts.append(getattr(snapshot, "content", "") or "")
    return "\n".join(p for p in parts if p)


# Keeps the original order of the links while dropping repeats.
def _extract_urls(text: str) -> list[str]:
    """Find URLs in text, strip trailing punctuation, and remove duplicates."""
    seen = set()
    urls = []
    for match in URL_REGEX.findall(text):
        url = match.rstrip(TRAILING_PUNCT)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


# Lets "music.reddit.com" match the "reddit.com" rule without matching "notreddit.com".
def _is_host(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _strip_tracking(host: str, query: str) -> str:
    site_keys: set[str] = set()
    site_prefixes: tuple[str, ...] = ()

    # Collect platform-specific keys that apply to this host.
    for domain, keys in SITE_STRIP_KEYS.items():
        if _is_host(host, domain):
            site_keys |= keys

    # Amazon uses many country domains, so match "amazon." anywhere in the host.
    if host.startswith("amazon.") or ".amazon." in host:
        site_keys |= AMAZON_STRIP_KEYS
        site_prefixes = AMAZON_STRIP_PREFIXES

    # Keep every param that is not on any strip list.
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    kept = [
        (k, v) for k, v in pairs
        if k not in GENERIC_STRIP_KEYS
        and not k.startswith(GENERIC_STRIP_PREFIXES)
        and k not in site_keys
        and not k.startswith(site_prefixes)
    ]

    # Return the original string when nothing changed, so re-encoding can't alter it.
    if len(kept) == len(pairs):
        return query
    return urllib.parse.urlencode(kept)

# Allowlist approach: anything not explicitly kept is removed, so new tracking params are caught.
def _keep_youtube_params(query: str) -> str:
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k in YOUTUBE_KEEP_PARAMS]
    if len(kept) == len(pairs):
        return query
    return urllib.parse.urlencode(kept)


def _sanitize_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()

        # YouTube uses an allowlist. All other hosts use the strip rules.
        if host in YOUTUBE_HOSTS:
            query = _keep_youtube_params(parsed.query)
        else:
            query = _strip_tracking(host, parsed.query)

        # Swap in the embed-friendly domain if one exists.
        new_netloc = DOMAIN_MAP.get(host, parsed.netloc)

        # Return the original URL unchanged if neither the domain nor the query changed.
        if new_netloc == parsed.netloc and query == parsed.query:
            return url

        return urllib.parse.urlunparse(parsed._replace(netloc=new_netloc, query=query))
    except Exception:
        return url


# ---------------------------------------------------------------------------
# Cog itself
# ---------------------------------------------------------------------------

class LinkSanitizer(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # Listens for messages, cleans any links it finds, replies with the fixed versions, and tries to suppress the original embed.
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Ignore bots and direct messages.
        if message.author.bot or not message.guild:
            return

        # Collect text (including forwards) and pull out the URLs.
        content = _get_message_text(message)
        urls = _extract_urls(content)
        if not urls:
            return

        # Clean each URL and keep only the ones that actually changed.
        new_links = []
        for url in urls:
            new_url = _sanitize_url(url)
            if new_url != url:
                new_links.append(new_url)

        if not new_links:
            return

        # Reply with the cleaned links first so the user isn't left waiting.
        reply_content = "🔗 **Fixed Links:**\n" + "\n".join(new_links)
        await message.reply(reply_content, mention_author=False)

        # Suppress the original embed if the bot can manage messages here, and give Discord a moment to generate the new embed on the fixed link.
        permissions = message.channel.permissions_for(message.guild.me)
        if permissions.manage_messages:
            await asyncio.sleep(2)
            try:
                await message.edit(suppress=True)
            except discord.HTTPException:
                pass
