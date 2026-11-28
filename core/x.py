"""Monitor X (Twitter) posts from configurable data sources."""

import random
import re
from dataclasses import dataclass, replace
from os import environ
from threading import Event
from typing import Any, Protocol, Self, Sequence
from urllib.parse import urlsplit

from archivist import ArchivistError, InternetArchiveSaveOptions
from clyde import AllowedMentions, Webhook
from clyde.components import (
    ActionRow,
    Container,
    LinkButton,
    MediaGallery,
    MediaGalleryItem,
    Section,
    Seperator,
    SeperatorSpacing,
    TextDisplay,
    Thumbnail,
    UnfurledMediaItem,
)
from clyde.markdown import Markdown
from clyde.timestamp import Timestamp
from environs import env
from loguru import logger

from .archive import InternetArchiveSession, ZiggyClient
from .config import XConfig
from .format import Format
from .state import StateStore, XCursor

USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{1,15}")
ARTICLE_URL_PATTERN = re.compile(
    r"\s*https?://(?:www\.)?(?:x|twitter)\.com/i/article/\d+\S*"
)
LIST_KINDS = {"unordered-list-item", "ordered-list-item"}
ALT_TEXT_MAX_LENGTH = 1_024
MEDIA_GALLERY_MAX_ITEMS = 10
MAIN_TEXT_MAX_LENGTH = 3_000
RELATED_TEXT_MAX_LENGTH = 800
WebhookDelivery = tuple[Webhook, str]


def _valid_https_url(url: str, hosts: set[str] | None = None) -> bool:
    """Return whether a URL is HTTPS and optionally uses an expected host."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False

    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and parsed.username is None
        and parsed.password is None
        and (hosts is None or parsed.hostname.casefold() in hosts)
    )


def _webhook_error(error: Exception, webhook_url: str) -> str:
    """Describe a webhook failure without exposing the webhook token."""
    detail: str = str(error).strip() or "No details"
    path_parts: list[str] = urlsplit(webhook_url).path.split("/")
    token: str = path_parts[4] if len(path_parts) > 4 else ""

    if token:
        detail = detail.replace(token, "<redacted>")

    return f"{type(error).__name__}: {detail}"


@dataclass(frozen=True, slots=True)
class XPostReference:
    """Identify another X post."""

    username: str
    post_id: str

    def __post_init__(self) -> None:
        """Validate an X post reference."""
        if not USERNAME_PATTERN.fullmatch(self.username) or not self.post_id.isdigit():
            raise ValueError("Invalid X post reference")


@dataclass(frozen=True, slots=True)
class XMedia:
    """Represent media attached to an X post."""

    url: str
    alt_text: str | None = None

    def __post_init__(self) -> None:
        """Validate attached media."""
        if not _valid_https_url(self.url):
            raise ValueError("Invalid X media URL")


@dataclass(frozen=True, slots=True)
class XArticleSegment:
    """Represent a run of article text sharing the same inline formatting."""

    text: str
    styles: frozenset[str] = frozenset()
    url: str | None = None


@dataclass(frozen=True, slots=True)
class XArticleBlock:
    """Represent one formatted article paragraph, heading, or list item."""

    kind: str
    segments: tuple[XArticleSegment, ...]
    depth: int = 0


@dataclass(frozen=True, slots=True)
class XArticle:
    """Represent an X article attached to a post."""

    title: str | None = None
    text: str | None = None
    blocks: tuple[XArticleBlock, ...] = ()

    @classmethod
    def parse(cls, data: object) -> "XArticle | None":
        """Build an article from FxEmbed, BetterTwitFix, or X GraphQL article data."""
        if not isinstance(data, dict):
            return None

        title: str | None = (
            data.get("title") if isinstance(data.get("title"), str) else None
        )
        title = title.strip() if title else None
        content: object = data.get("content") or data.get("content_state")
        raw_blocks: object = (
            content.get("blocks") if isinstance(content, dict) else None
        )
        entities: dict[str, dict[str, Any]] = cls._entities(
            content.get("entityMap") if isinstance(content, dict) else None
        )
        blocks: tuple[XArticleBlock, ...] = ()

        if isinstance(raw_blocks, list):
            blocks = tuple(
                block
                for raw in raw_blocks
                if isinstance(raw, dict) and (block := cls._block(raw, entities))
            )

        text: str | None = None

        if blocks:
            text = "\n\n".join(
                "".join(segment.text for segment in block.segments).strip()
                for block in blocks
            )
        else:
            for key in ("plain_text", "text"):
                if isinstance(data.get(key), str) and data[key].strip():
                    text = data[key]

                    break

        if not text and isinstance(data.get("preview_text"), str):
            text = data["preview_text"].strip()

        text = text or None

        return cls(title or None, text, blocks) if title or text else None

    @staticmethod
    def _entities(entity_map: object) -> dict[str, dict[str, Any]]:
        """Index Draft.js entities by key, accepting dictionary or list maps."""
        entities: dict[str, dict[str, Any]] = {}
        items: list[tuple[object, object]] = []

        if isinstance(entity_map, dict):
            items = list(entity_map.items())
        elif isinstance(entity_map, list):
            items = [
                (item.get("key"), item.get("value", item))
                for item in entity_map
                if isinstance(item, dict)
            ]

        for key, value in items:
            if isinstance(value, dict):
                entities[str(key)] = value

        return entities

    @staticmethod
    def _block(
        raw: dict[str, Any], entities: dict[str, dict[str, Any]]
    ) -> XArticleBlock | None:
        """Split a Draft.js block into segments at every formatting boundary."""
        text: object = raw.get("text")
        kind: object = raw.get("type")

        if (
            not isinstance(text, str)
            or not isinstance(kind, str)
            or kind == "atomic"
            or not text.strip()
        ):
            return None

        # Draft.js offsets count UTF-16 code units
        units: bytes = text.encode("utf-16-le")
        total: int = len(units) // 2
        ranges: list[tuple[int, int, str, str | None]] = []

        for item in raw.get("inlineStyleRanges") or ():
            if isinstance(item, dict) and isinstance(item.get("style"), str):
                offset, length = item.get("offset"), item.get("length")

                if isinstance(offset, int) and isinstance(length, int) and length > 0:
                    ranges.append((offset, offset + length, item["style"], None))

        for item in raw.get("entityRanges") or ():
            if not isinstance(item, dict):
                continue

            entity: dict[str, Any] = entities.get(str(item.get("key")), {})
            entity_data: Any = entity.get("data")
            url: Any = entity_data.get("url") if isinstance(entity_data, dict) else None
            offset, length = item.get("offset"), item.get("length")

            if (
                str(entity.get("type")).upper() == "LINK"
                and isinstance(url, str)
                and _valid_https_url(url)
                and isinstance(offset, int)
                and isinstance(length, int)
                and length > 0
            ):
                ranges.append((offset, offset + length, "Link", url))

        block_data: Any = raw.get("data")
        urls: Any = block_data.get("urls") if isinstance(block_data, dict) else None

        # Bare links such as "example.com/path" are listed without an entity
        for item in urls if isinstance(urls, list) else ():
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue

            link_text: str = item["text"].strip()
            link_url: str = link_text if "://" in link_text else f"https://{link_text}"
            start, end = item.get("fromIndex"), item.get("toIndex")

            if (
                _valid_https_url(link_url)
                and isinstance(start, int)
                and isinstance(end, int)
                and start < end
            ):
                ranges.append((start, end, "Link", link_url))

        points: list[int] = sorted(
            {0, total, *(min(max(point, 0), total) for r in ranges for point in r[:2])}
        )
        segments: list[XArticleSegment] = []

        for start, end in zip(points, points[1:]):
            piece: str = units[start * 2 : end * 2].decode("utf-16-le", "replace")
            covering = [r for r in ranges if r[0] <= start and r[1] >= end]
            link: str | None = next((r[3] for r in covering if r[2] == "Link"), None)
            styles: frozenset[str] = frozenset(r[2] for r in covering if r[2] != "Link")

            if segments and segments[-1].styles == styles and segments[-1].url == link:
                piece = segments.pop().text + piece

            segments.append(XArticleSegment(piece, styles, link))

        depth: object = raw.get("depth")

        return XArticleBlock(
            kind, tuple(segments), depth if isinstance(depth, int) else 0
        )


@dataclass(frozen=True, slots=True)
class XPost:
    """Represent a source-neutral X post."""

    post_id: str
    url: str
    username: str
    display_name: str
    created_at: int
    source: str
    text: str | None = None
    bio: str | None = None
    profile_image_url: str | None = None
    media: tuple[XMedia, ...] = ()
    possibly_sensitive: bool = False
    is_reply: bool = False
    is_quote: bool = False
    is_repost: bool = False
    reply_to: XPostReference | None = None
    quote_of: XPostReference | None = None
    repost_of: XPostReference | None = None
    article: XArticle | None = None

    def __post_init__(self) -> None:
        """Validate normalized X post data."""
        if not self.post_id.isdigit():
            raise ValueError("Invalid X post ID")
        if not USERNAME_PATTERN.fullmatch(self.username):
            raise ValueError("Invalid X username")
        if self.created_at <= 0:
            raise ValueError("Invalid X post timestamp")
        if not _valid_https_url(
            self.url, {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
        ):
            raise ValueError("Invalid X post URL")
        if self.profile_image_url and not _valid_https_url(self.profile_image_url):
            raise ValueError("Invalid X profile image URL")


@dataclass(frozen=True, slots=True)
class XFeed:
    """Contain the posts and polling metadata returned by a data source."""

    username: str
    posts: tuple[XPost, ...]
    max_age: float | None = None
    complete: bool = True


class XDataSource(Protocol):
    """Provide normalized X post data."""

    retries: int
    retry_delay: float

    def fetch_user(self, username: str, cursor: XCursor | None = None) -> XFeed | None:
        """Fetch the latest available posts for an X user."""
        ...

    def fetch_post(self, username: str, post_id: str) -> XPost | None:
        """Fetch one X post."""
        ...


class XInstance:
    """Class representing an X instance configuration."""

    base_url: str = "https://x.com/"

    def __init__(
        self: Self,
        sources: Sequence[XDataSource],
        state: StateStore,
        archive_session: InternetArchiveSession | ZiggyClient | None = None,
    ) -> None:
        """Initialize an X instance with its post data sources."""
        self.sources: tuple[XDataSource, ...] = tuple(sources)
        self.state: StateStore = state
        self.archive_client: InternetArchiveSession | ZiggyClient | None = (
            archive_session
        )
        self.archive_options: InternetArchiveSaveOptions | None = (
            InternetArchiveSaveOptions(capture_screenshot=True, save_to_archive=True)
            if isinstance(archive_session, InternetArchiveSession)
            and archive_session.authenticated
            else None
        )
        self.index: int = 0
        self.state_key: str = ""
        self.usernames: tuple[str, ...] = ()
        self.webhook_urls: tuple[str, ...] = ()
        self.require_media: bool = False
        self.require_keyword: tuple[str, ...] = ()
        self.exclude_reply: bool = False
        self.exclude_repost: bool = False
        self.exclude_keyword: tuple[str, ...] = ()
        self.proxy: bool = False
        self.proxy_name: str = "X"
        self.archive_base_url: str = "https://nitter.app/"

    def log(self: Self, username: str | None = None, post_id: str | None = None) -> str:
        """Craft the head of a log message given an instance and username."""
        head: str = "X"

        head += f"[{self.index:,}]"

        if username:
            head += f"[@{username}]"

        if post_id:
            head += f"[{post_id}]"

        return head

    def start(self: Self, config: XConfig, index: int, stop: Event) -> None:
        """Run a continuous loop for the usernames within the X instance."""
        self.index = index
        self.state_key = config.state_key
        self.usernames = config.usernames
        self.webhook_urls = (
            (config.discord_webhook_url,)
            if config.discord_webhook_url is not None
            else config.discord_webhook_urls
        )
        self.require_media = config.require_media
        self.require_keyword = config.require_keyword
        self.exclude_reply = config.exclude_reply
        self.exclude_repost = config.exclude_repost
        self.exclude_keyword = config.exclude_keyword
        self.proxy = config.proxy
        self.proxy_name = config.proxy_name if config.proxy else "X"
        self.base_url = (
            f"https://{config.proxy_host}/" if config.proxy else "https://x.com/"
        )
        self.archive_base_url = f"https://{config.proxy_host}/"

        for source in self.sources:
            source.retries = config.retries
            source.retry_delay = config.retry_delay

        logger.info(f"{self.log()} Loaded instance configuration")

        cooldown_configured: float = config.cooldown

        if self.archive_client:
            if isinstance(self.archive_client, ZiggyClient):
                logger.info(
                    f"{self.log()} Enabled Ziggy archive queue submissions "
                    f"via {self.archive_client.api_url} "
                    f"(identifier={self.archive_client.identifier!r})"
                )
            else:
                mode: str = (
                    "authenticated"
                    if self.archive_client.authenticated
                    else "anonymous"
                )
                logger.info(f"{self.log()} Enabled {mode} Internet Archive captures")

        while not stop.is_set():
            cooldown: float = cooldown_configured

            for index, username in enumerate(self.usernames):
                if stop.is_set():
                    return

                if environ.get("DEBUG_STATE"):
                    debug_created_at: int = env.int("DEBUG_STATE")
                    self.state.set(
                        self.state_key,
                        username,
                        XCursor(debug_created_at, "0"),
                        force=True,
                    )

                cooldown_new: float | None = self.watch_user(username)

                if cooldown_new and cooldown_new > cooldown:
                    cooldown = cooldown_new

                if (index + 1) < len(self.usernames):
                    # Wait between watching users to avoid API load
                    if stop.wait(random.uniform(3.0, 10.0)):
                        return

            logger.info(f"{self.log()} Instance is sleeping for {int(cooldown):,}s...")

            stop.wait(cooldown)

    def watch_user(self: Self, username: str) -> float | None:
        """Process user data and trigger notifications."""
        logger.info(f"{self.log(username)} Checking for new posts...")

        polling_cursor: XCursor | None = self.state.get(self.state_key, username)
        feed: XFeed | None = self.fetch_user(username, polling_cursor)

        if not feed:
            logger.debug(f"{self.log(username)} Received invalid data")
            logger.trace(f"{self.log(username)} {feed=}")

            return

        if not feed.posts:
            logger.debug(f"{self.log(username)} Received an empty feed")

            return feed.max_age

        username = feed.username
        posts: tuple[XPost, ...] = feed.posts

        cursor: XCursor | None = self.state.get(self.state_key, username)

        if cursor is None:
            latest: XPost = max(
                posts,
                key=lambda post: XCursor(post.created_at, post.post_id).sort_key(),
            )
            cursor = XCursor(latest.created_at, latest.post_id)
            self.state.set(self.state_key, username, cursor)

            logger.info(
                f"{self.log(username)} Set initial state ({cursor.created_at}, {cursor.post_id})"
            )

            return feed.max_age

        for post in posts:
            post_id: str = post.post_id
            post_cursor = XCursor(post.created_at, post_id)

            if not post_cursor.is_after(cursor):
                logger.debug(
                    f"{self.log(username, post_id)} Skipped post, not newer than state"
                )
                logger.trace(f"{self.log(username, post_id)} {post=}")

                continue

            if reason := self.filter_reason(post):
                logger.debug(f"{self.log(username, post_id)} Skipped post, {reason}")
                logger.trace(f"{self.log(username, post_id)} {post=}")
                self.state.set(self.state_key, username, post_cursor)
                cursor = post_cursor

                continue

            logger.success(
                f"{self.log(username, post_id)} Discovered new post {post.url}"
            )

            deliveries: tuple[WebhookDelivery, ...] = self.notify(post)
            archive_url: str | None = self.archive_post(post)

            if archive_url:
                self.add_archive_button(deliveries, archive_url)

            self.state.set(self.state_key, username, post_cursor)
            cursor = post_cursor

            logger.info(
                f"{self.log(username)} Set latest state ({cursor.created_at}, {cursor.post_id})"
            )

        logger.info(f"{self.log(username)} {len(posts):,} posts processed")

        return feed.max_age

    def filter_reason(self: Self, post: XPost) -> str | None:
        """Return the configured reason a post should be filtered."""
        post_text: str = post.text or ""
        folded_text: str = post_text.casefold()

        if self.require_keyword and not any(
            keyword.casefold() in folded_text for keyword in self.require_keyword
        ):
            return "keyword requirement not met"
        if self.require_media and not post.media:
            return "media requirement not met"
        if self.exclude_reply and post.is_reply:
            return "replies excluded"
        if self.exclude_repost and post.is_repost:
            return "reposts excluded"

        if keyword := next(
            (
                keyword
                for keyword in self.exclude_keyword
                if keyword.casefold() in folded_text
            ),
            None,
        ):
            return f"keyword {keyword} excluded"

        return None

    def fetch_user(
        self: Self, username: str, cursor: XCursor | None = None
    ) -> XFeed | None:
        """Fetch and safely merge available feeds for an X user."""
        feeds: list[XFeed] = []

        for source in self.sources:
            feed: XFeed | None = source.fetch_user(username, cursor)

            if feed:
                feeds.append(feed)

        if not feeds:
            return

        complete_feeds: list[XFeed] = [feed for feed in feeds if feed.complete]

        if not complete_feeds:
            logger.warning(
                f"{self.log(username)} No complete source feed was available"
            )

            return

        posts_by_id: dict[str, XPost] = {}
        latest_complete_cursor: XCursor | None = max(
            (
                XCursor(post.created_at, post.post_id)
                for feed in complete_feeds
                for post in feed.posts
            ),
            key=XCursor.sort_key,
            default=None,
        )

        for feed in feeds:
            for post in feed.posts:
                post_cursor = XCursor(post.created_at, post.post_id)

                if not feed.complete and (
                    latest_complete_cursor is None
                    or post_cursor.is_after(latest_complete_cursor)
                ):
                    continue

                posts_by_id.setdefault(post.post_id, post)

        posts: tuple[XPost, ...] = tuple(
            sorted(
                posts_by_id.values(),
                key=lambda post: XCursor(post.created_at, post.post_id).sort_key(),
            )
        )
        max_ages: list[float] = [
            feed.max_age for feed in complete_feeds if feed.max_age is not None
        ]

        return XFeed(
            username=complete_feeds[0].username,
            posts=posts,
            max_age=max(max_ages) if max_ages else None,
        )

    def fetch_post(self: Self, username: str, post_id: str) -> XPost | None:
        """Fetch a post and supplement it with the first available author bio."""
        fallback: XPost | None = None

        for source in self.sources:
            post: XPost | None = source.fetch_post(username, post_id)

            if post and post.post_id == post_id:
                if post.bio:
                    return replace(fallback, bio=post.bio) if fallback else post

                fallback = fallback or post

                continue

            if post:
                logger.error(
                    f"{self.log(username, post_id)} {type(source).__name__} returned the wrong post"
                )

        return fallback

    def archive_post(self: Self, post: XPost) -> str | None:
        """Archive a post and return its Internet Archive URL when available."""
        if not self.archive_client:
            return

        archive_target: str = Format.x_url(post.url, self.archive_base_url)

        if isinstance(self.archive_client, ZiggyClient):
            receipt: str | None = self.archive_client.save(archive_target)

            if receipt:
                logger.success(
                    f"{self.log(post.username, post.post_id)} Queued post for archival "
                    f"with Ziggy receipt {receipt}"
                )

            # Media is queued using its original X-hosted URL, never the proxy
            for media_url in dict.fromkeys(media.url for media in post.media):
                media_receipt: str | None = self.archive_client.save(media_url)

                if media_receipt:
                    logger.success(
                        f"{self.log(post.username, post.post_id)} Queued media "
                        f"{media_url} for archival with Ziggy receipt {media_receipt}"
                    )

            return None

        try:
            capture = self.archive_client.save(archive_target, self.archive_options)
        except ArchivistError as error:
            logger.opt(exception=error).error(
                f"{self.log(post.username, post.post_id)} Internet Archive capture failed"
            )

            return

        archive_url: str = capture.archive_url()
        logger.success(
            f"{self.log(post.username, post.post_id)} Archived post {archive_url}"
        )

        return archive_url

    def notify(self: Self, post: XPost) -> tuple[WebhookDelivery, ...]:
        """Send a Discord Webhook notification and return its message handles."""
        post_containers: list[Container] = []
        original_post: XPost | None = None

        if post.reply_to:
            reply_parent: XPost | None = self.fetch_post(
                post.reply_to.username, post.reply_to.post_id
            )

            if reply_parent:
                post_containers.append(
                    self.build_post(
                        reply_parent, True, include_footer=False, include_media=True
                    )
                )

        post_containers.append(self.build_post(post, include_footer=False))
        quote_of: XPostReference | None = post.quote_of

        if post.repost_of:
            repost: XPost | None = self.fetch_post(
                post.repost_of.username, post.repost_of.post_id
            )

            if repost:
                original_post = repost
                post_containers.append(
                    self.build_post(
                        repost, True, include_footer=False, include_media=True
                    )
                )
                quote_of = repost.quote_of or quote_of

        if quote_of:
            quote_post: XPost | None = self.fetch_post(
                quote_of.username, quote_of.post_id
            )

            if quote_post:
                original_post = original_post or quote_post
                post_containers.append(
                    self.build_post(
                        quote_post, True, include_footer=False, include_media=True
                    )
                )

        container: Container = post_containers[0]

        for post_container in post_containers[1:]:
            container.add_component(
                Seperator(divider=False, spacing=SeperatorSpacing.LARGE)
            )
            container.add_component(post_container.components)

        container.add_component(Seperator(divider=True, spacing=SeperatorSpacing.SMALL))
        container.add_component(self.build_post_footer(post))

        logger.debug(f"{self.log(post.username, post.post_id)} Built Webhook for post")
        deliveries: list[WebhookDelivery] = []

        for webhook_url in self.webhook_urls:
            webhook = Webhook(
                url=webhook_url, allowed_mentions=AllowedMentions(parse=[])
            )
            webhook.add_component(container)
            webhook.add_component(self.build_post_outbound(post, original_post))
            webhook.set_wait(True)

            try:
                response = webhook.execute()
                message_id = response.json().get("id")
            except Exception as error:
                raise RuntimeError(
                    f"Discord webhook delivery failed: {_webhook_error(error, webhook_url)}"
                ) from None

            if not isinstance(message_id, str) or not message_id:
                raise RuntimeError("Discord webhook delivery returned no message ID")

            deliveries.append((webhook, message_id))

        return tuple(deliveries)

    def add_archive_button(
        self: Self, deliveries: tuple[WebhookDelivery, ...], archive_url: str
    ) -> None:
        """Add an Internet Archive link to delivered webhook messages."""
        for webhook, message_id in deliveries:
            if not isinstance(webhook.components, list) or not isinstance(
                webhook.components[-1], ActionRow
            ):
                raise AssertionError("Webhook outbound actions were not initialized")

            outbound: ActionRow = webhook.components[-1]
            powered_by: LinkButton = outbound.components[-1]
            outbound.remove_component(powered_by)
            outbound.add_component(
                [
                    LinkButton(label="View Post on Internet Archive", url=archive_url),
                    powered_by,
                ]
            )

            try:
                webhook.edit_message(message_id)
            except Exception as error:
                raise RuntimeError(
                    f"Discord webhook edit failed: {_webhook_error(error, webhook.url)}"
                ) from None

    def build_post(
        self: Self,
        post: XPost,
        mini: bool = False,
        *,
        include_footer: bool = True,
        include_media: bool = False,
    ) -> Container:
        """Build a Discord Container Component for the provided X post."""
        head: Section = self.build_post_head(post, mini)
        body: TextDisplay | None = self.build_post_body(
            post, RELATED_TEXT_MAX_LENGTH if mini else MAIN_TEXT_MAX_LENGTH
        )
        article: TextDisplay | None = self.build_post_article(
            post, RELATED_TEXT_MAX_LENGTH if mini else MAIN_TEXT_MAX_LENGTH
        )
        media: tuple[MediaGallery, ...] = (
            self.build_post_media(post) if include_media or not mini else ()
        )

        container: Container = Container(components=[head], accent_color="#000000")

        if body and not post.is_repost:
            container.add_component(body)

        if article and not post.is_repost:
            container.add_component(article)

        if media and not post.is_repost:
            container.add_component(list(media))

        if include_footer:
            container.add_component(
                Seperator(divider=True, spacing=SeperatorSpacing.SMALL)
            )
            container.add_component(self.build_post_footer(post))

        logger.debug(
            f"{self.log(post.username, post.post_id)} Built Container for post"
        )
        logger.trace(f"{self.log(post.username, post.post_id)} {container=}")

        return container

    def build_post_head(self: Self, post: XPost, mini: bool = False) -> Section:
        """Build a Discord Section Component for the provided X post."""
        name_username: str = Markdown.masked_link(
            Format.link_label(f"@{post.username}"), f"{self.base_url}{post.username}"
        )
        name_display: str = Format.escape_markdown(post.display_name)
        avatar: str | None = post.profile_image_url
        bio: str | None = post.bio

        if bio:
            bio = Format.x_text(bio, self.base_url, rewrite_urls=self.proxy)

        if avatar:
            accessory: Thumbnail | LinkButton = Thumbnail(
                media=UnfurledMediaItem(url=avatar.replace("_normal", "")),
                description=f"X user @{post.username}'s avatar.",
            )
        else:
            accessory = LinkButton(
                label="View Profile", url=f"{self.base_url}{post.username}"
            )

        if mini:
            head_content: list[str] = [
                Markdown.bold(f"{name_display} ({name_username})")
            ]

            if bio:
                head_content.append(Markdown.subtext(bio))

            return Section(
                components=[TextDisplay(content=content) for content in head_content],
                accessory=accessory,
            )

        head_content = [Markdown.header_1(f"{name_display} ({name_username})")]

        if bio:
            head_content.append(Markdown.subtext(bio))

        head: Section = Section(
            components=[TextDisplay(content=content) for content in head_content],
            accessory=accessory,
        )

        logger.debug(f"{self.log(post.username, post.post_id)} Built head for post")
        logger.trace(f"{self.log(post.username, post.post_id)} {head=}")

        return head

    def build_post_body(self: Self, post: XPost, max_length: int) -> TextDisplay | None:
        """Build a Discord Text Display Component for the provided X post."""
        text: str | None = self.compose_post_text(post)

        if not text:
            return

        text = Format.x_text(
            text, self.base_url, max_length=max_length - 4, rewrite_urls=self.proxy
        )

        # Text may have become None after formatting
        if not text:
            return

        body: TextDisplay = TextDisplay(content=Markdown.block_quote(text))

        logger.debug(f"{self.log(post.username, post.post_id)} Built body for post")
        logger.trace(f"{self.log(post.username, post.post_id)} {body=}")

        return body

    @staticmethod
    def compose_post_text(post: XPost) -> str | None:
        """Return post text without the link to its attached article."""
        text: str | None = post.text
        article: XArticle | None = post.article

        if not article or not (article.title or article.text):
            return text

        remainder: str = ARTICLE_URL_PATTERN.sub("", text or "").strip()
        title: str = (article.title or "").strip()

        # Drop text that only repeats the article title
        if remainder.removeprefix("📝").strip() in ("", title):
            return None

        return remainder

    def build_post_article(
        self: Self, post: XPost, max_length: int
    ) -> TextDisplay | None:
        """Build a Discord Text Display Component for the post's article."""
        article: XArticle | None = post.article

        if not article:
            return

        title: str | None = (
            Markdown.header_3(
                Format.x_text(article.title, self.base_url, rewrite_urls=self.proxy)
                or ""
            )
            if article.title
            else None
        )
        # Reserve room for the title, the paragraph break, and the quote marker
        body_length: int = (
            max_length - len(title or "") - 2 - len(Markdown.block_quote(""))
        )
        body: str | None = self.format_article_body(article, body_length)
        content: str = "\n\n".join(part for part in (title, body) if part)

        if not content:
            return

        logger.debug(f"{self.log(post.username, post.post_id)} Built article for post")

        return TextDisplay(content=Markdown.block_quote(content))

    def format_article_body(
        self: Self, article: XArticle, max_length: int
    ) -> str | None:
        """Render article blocks as Discord Markdown, truncating between blocks."""
        plain: str | None = Format.x_text(
            article.text, self.base_url, max_length=max_length, rewrite_urls=self.proxy
        )

        if not article.blocks:
            return plain

        # Consecutive list items of one kind are rendered as a single list
        rendered: list[str] = []
        index: int = 0

        while index < len(article.blocks):
            block: XArticleBlock = article.blocks[index]
            group: list[XArticleBlock] = [block]

            if block.kind in LIST_KINDS:
                while (
                    index + len(group) < len(article.blocks)
                    and article.blocks[index + len(group)].kind == block.kind
                ):
                    group.append(article.blocks[index + len(group)])

            index += len(group)
            items: list[str | dict[str, str | int]] = [
                {
                    "value": self.format_article_inline(item),
                    "indent": min(item.depth, 10),
                }
                for item in group
            ]

            if block.kind == "unordered-list-item":
                rendered.append(Markdown.bulleted_list(items))
            elif block.kind == "ordered-list-item":
                rendered.append(Markdown.numbered_list(items))
            else:
                rendered.append(self.format_article_block(block))

        result: str = ""

        for position, piece in enumerate(rendered):
            candidate: str = f"{result}\n\n{piece}" if result else piece
            reserve: int = 5 if position + 1 < len(rendered) else 0

            if len(candidate) + reserve > max_length:
                # A first block that cannot fit falls back to plain truncated text
                return f"{result}\n\n..." if result else plain

            result = candidate

        return result or None

    def format_article_block(self: Self, block: XArticleBlock) -> str:
        """Render one non-list article block."""
        text: str = self.format_article_inline(block)

        match block.kind:
            case "header-one":
                return Markdown.header_1(text)
            case "header-two":
                return Markdown.header_2(text)
            case "header-three" | "header-four" | "header-five" | "header-six":
                return Markdown.header_3(text)
            case "code-block":
                return Markdown.code_block(
                    "".join(segment.text for segment in block.segments)
                )
            case "blockquote":
                return Markdown.block_quote(text, multi_line=False)

        return text

    def format_article_inline(self: Self, block: XArticleBlock) -> str:
        """Render a block's segments with their inline formatting."""
        return "".join(
            self.format_article_segment(segment) for segment in block.segments
        )

    def format_article_segment(self: Self, segment: XArticleSegment) -> str:
        """Escape one segment and wrap each of its lines in its styles."""
        lines: list[str] = []

        for line in segment.text.split("\n"):
            core: str = line.strip()

            if not core:
                lines.append(line)

                continue

            lead: str = line[: len(line) - len(line.lstrip())]
            trail: str = line[len(line.rstrip()) :]
            styles: frozenset[str] = segment.styles

            if "Code" in styles:
                formatted: str = Markdown.inline_code(core)
            else:
                formatted = (
                    Format.x_text(core, self.base_url, rewrite_urls=self.proxy) or ""
                )

                if segment.url:
                    formatted = Markdown.masked_link(
                        # Discord shows escapes in link labels literally
                        re.sub(r"([\\\[\]])", r"\\\1", core),
                        segment.url,
                    )
                if "Bold" in styles:
                    formatted = Markdown.bold(formatted)
                if "Italic" in styles:
                    formatted = Markdown.italics(formatted)
                if "Underline" in styles:
                    formatted = Markdown.underline(formatted)
                if "Strikethrough" in styles:
                    formatted = Markdown.strikethrough(formatted)

            lines.append(f"{lead}{formatted}{trail}")

        return "\n".join(lines)

    def build_post_media(self: Self, post: XPost) -> tuple[MediaGallery, ...]:
        """Build Discord Media Gallery Components for the provided X post."""
        if not post.media:
            return ()

        items: list[MediaGalleryItem] = []

        for post_media in post.media:
            item: MediaGalleryItem = MediaGalleryItem(
                media=UnfurledMediaItem(url=post_media.url)
            )

            if post_media.alt_text:
                item.set_description(post_media.alt_text[:ALT_TEXT_MAX_LENGTH])

            if post.possibly_sensitive:
                item.set_spoiler(True)

            items.append(item)

        media: tuple[MediaGallery, ...] = tuple(
            MediaGallery(items=items[start : start + MEDIA_GALLERY_MAX_ITEMS])
            for start in range(0, len(items), MEDIA_GALLERY_MAX_ITEMS)
        )

        logger.debug(
            f"{self.log(post.username, post.post_id)} Built {len(media):,} media galleries for post"
        )
        logger.trace(f"{self.log(post.username, post.post_id)} {media=}")

        return media

    def build_post_footer(self: Self, post: XPost) -> TextDisplay:
        """Build a footer for the provided X post."""
        posted: int = post.created_at
        ts_long: str = Timestamp.long_date_time(posted)
        ts_relative: str = Timestamp.relative_time(posted)

        action: str = "Posted"

        if post.is_repost:
            action = "Reposted"
        elif post.is_quote:
            action = "Quoted"
        elif post.is_reply:
            action = "Replied"

        footer: TextDisplay = TextDisplay(
            content=Markdown.subtext(
                f"{action} {ts_long} ({ts_relative}) [{post.source}]"
            )
        )

        logger.debug(f"{self.log(post.username, post.post_id)} Built footer for post")
        logger.trace(f"{self.log(post.username, post.post_id)} {footer=}")

        return footer

    def build_post_outbound(
        self: Self,
        post: XPost,
        original_post: XPost | None = None,
        archive_url: str | None = None,
    ) -> ActionRow:
        """Build actions for the provided X post."""
        post_url: str = (
            Format.x_url(post.url, self.base_url) if self.proxy else post.url
        )
        components: list[LinkButton] = [
            LinkButton(label=f"View Post on {self.proxy_name}", url=post_url)
        ]
        original: XPostReference | None = post.repost_of or post.quote_of

        if original:
            original_username: str = (
                original_post.username
                if original_post and original_post.post_id == original.post_id
                else original.username
            )
            components.append(
                LinkButton(
                    label=f"View Original Post on {self.proxy_name}",
                    url=f"{self.base_url}{original_username}/status/{original.post_id}",
                )
            )

        if archive_url:
            components.append(
                LinkButton(label="View Post on Internet Archive", url=archive_url)
            )

        components.append(
            LinkButton(
                label="Powered by Bluebird", url="https://github.com/EthanC/Bluebird"
            )
        )
        outbound: ActionRow = ActionRow(components=components)

        logger.debug(
            f"{self.log(post.username, post.post_id)} Built outbound links for post"
        )
        logger.trace(f"{self.log(post.username, post.post_id)} {outbound=}")

        return outbound
