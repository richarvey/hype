import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import feedparser
import requests
import schedule
from mastodon import Mastodon

from .config import Config

# Mastodon's default limit for the profile bio
DEFAULT_MAX_NOTE_LENGTH = 500
# Remembers which avatar and header were uploaded last
IMAGE_STATE_PATH = "secrets/profile_images.json"
# Remembers the day of the last trending tags post
TAGS_STATE_PATH = "secrets/trending_tags.json"
# The daily post may be up to this late, e.g. when a boost run is in progress
TAGS_POST_WINDOW = timedelta(hours=1)
TAGS_POST_SIZE = 10
# Remembers article GUIDs and links already posted from RSS feeds
RSS_STATE_PATH = "secrets/rss_feeds.json"
RSS_FETCH_TIMEOUT = 30


class Hype:
    def __init__(self, config: Config) -> None:
        self.config = config
        logging.basicConfig(
            format="%(asctime)s %(levelname)-8s %(message)s",
            level=logging.getLevelName(self.config.log_level),
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self.log = logging.getLogger("hype")
        self.log.info("Config loaded")

    def login(self):
        self.log.info(f"Logging in to {self.config.bot_account.server}")
        self.client = Mastodon(
            api_base_url=self.config.bot_account.server,
            access_token=self.config.bot_account.access_token
          )

    def update_profile(self):
        self.log.info("Update bot profile")
        note = self.build_profile_note(
            self.config.profile_prefix,
            [str(instance) for instance in self.config.subscribed_instances],
            self.max_note_length(),
        )
        fields = [(key, value) for key, value in self.config.fields.items()]
        # A failed profile update must not stop the bot from boosting
        try:
            account = self.client.account_update_credentials(
                note=note, bot=True, discoverable=True, fields=fields
            )
        except Exception as e:
            self.log.error(f"Could not update bot profile - {e}")
        else:
            if note and not account.get("note"):
                self.log.warning(
                    "Profile was updated but the server returned an empty bio"
                )
            else:
                self.log.info(
                    f"Bot profile updated ({len(note)} characters in bio)"
                )
        self.update_profile_images()

    def update_profile_images(self):
        """Upload the configured avatar and header if the profile differs.

        The server re-encodes uploaded images, so they cannot be compared
        with the local files directly. Instead the checksum of every
        uploaded file is remembered together with the image URL the server
        returned for it. An image is uploaded again when the local file
        changed or when the profile shows a different image.
        """
        images = {"avatar": self.config.avatar, "header": self.config.header}
        if not any(images.values()):
            return
        try:
            state = self.load_image_state()
            account = self.client.account_verify_credentials()
            for kind, path in images.items():
                if not path:
                    continue
                if not os.path.isfile(path):
                    self.log.warning(f"Profile {kind}: file {path} not found")
                    continue
                with open(path, "rb") as image_file:
                    checksum = hashlib.sha256(image_file.read()).hexdigest()
                known = state.get(kind) or {}
                if (
                    known.get("sha256") == checksum
                    and known.get("url") == account.get(kind)
                ):
                    self.log.info(f"Profile {kind} is up to date")
                    continue
                self.log.info(f"Profile {kind} does not match {path}, uploading")
                account = self.client.account_update_credentials(**{kind: path})
                state[kind] = {"sha256": checksum, "url": account.get(kind)}
                self.save_image_state(state)
        except Exception as e:
            self.log.error(f"Could not update profile images - {e}")

    def load_image_state(self) -> dict:
        return self.load_state(IMAGE_STATE_PATH)

    def save_image_state(self, state: dict):
        self.save_state(IMAGE_STATE_PATH, state)

    def load_state(self, path: str) -> dict:
        try:
            with open(path, "r") as state_file:
                state = json.load(state_file)
                return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, path: str, state: dict):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as state_file:
                json.dump(state, state_file)
        except OSError as e:
            self.log.warning(f"Could not save state to {path} - {e}")

    def max_note_length(self) -> int:
        # Servers reject a bio that is longer than their configured limit
        try:
            return int(
                self.client.instance_v2()["configuration"]["accounts"][
                    "max_note_length"
                ]
            )
        except Exception:
            return DEFAULT_MAX_NOTE_LENGTH

    @staticmethod
    def build_profile_note(prefix: str, instances: list, max_length: int) -> str:
        lines = [prefix.strip()] if prefix and prefix.strip() else []
        for index, instance in enumerate(instances):
            remaining = len(instances) - index - 1
            suffix = f"… and {remaining} more" if remaining else ""
            candidate = lines + [f"- {instance}"] + ([suffix] if suffix else [])
            if len("\n".join(candidate)) > max_length:
                # Does not fit: say how many instances were left out instead
                lines.append(f"… and {remaining + 1} more")
                break
            lines.append(f"- {instance}")
        return "\n".join(lines)[:max_length]

    def boost(self):
        self.log.info("Run boost")
        self.boost_trending()
        self.boost_accounts()

    def boost_trending(self):
        for instance in self.config.subscribed_instances:
            try:
                # Create mastodon API client
                mastodon_client = self.init_client(instance.name)
                # Fetch statuses from every subscribed instance
                trending_statuses = mastodon_client.trending_statuses()[
                    : instance.limit
                ]
                if not trending_statuses:
                    self.log.info(f"{instance.name}: no trending posts")
                self.boost_statuses(instance.name, trending_statuses)
            except Exception as e:
                self.log.error(
                    f"{instance.name}: Could not fetch instance. Sorry. - {e}"
                )

    def boost_accounts(self):
        for account in self.config.subscribed_accounts:
            try:
                # Ask the account's home instance, it has the complete timeline
                mastodon_client = self.init_client(account.instance)
                remote_account = mastodon_client.account_lookup(account.username)
                statuses = mastodon_client.account_statuses(
                    remote_account["id"],
                    exclude_replies=True,
                    exclude_reblogs=True,
                    limit=account.limit,
                )
                # Only boost what the author posted publicly
                statuses = [
                    status for status in statuses if status["visibility"] == "public"
                ]
                if not statuses:
                    self.log.info(f"{account.handle}: no recent public posts")
                # Oldest first, so boosts appear in the order they were posted
                self.boost_statuses(account.handle, list(reversed(statuses)))
            except Exception as e:
                self.log.error(
                    f"{account.handle}: Could not fetch account. Sorry. - {e}"
                )

    def boost_statuses(self, source: str, remote_statuses: list):
        counter = 0
        for remote_status in remote_statuses:
            counter += 1
            progress = f"{source}: {counter}/{len(remote_statuses)}"
            # Get snowflake-id of status on the instance where the status will be boosted  # noqa: E501
            status = self.client.search_v2(
                remote_status["uri"], result_type="statuses"
            )["statuses"]
            if len(status) > 0:
                status = status[0]
                # check if post comes from a filtered instance
                source_account = status["account"]["acct"].split("@")
                server = source_account[-1]
                filtered = server in self.config.filtered_instances
                already_boosted = status["reblogged"]
                missing_alt_text = (
                    self.config.ignore_no_alt_txt
                    and self.has_media_without_alt_text(status)
                )
                # Boost if not already boosted
                if already_boosted:
                    action = "ignore (already boosted)"
                elif filtered:
                    action = "ignore (filtered instance)"
                elif missing_alt_text:
                    action = "ignore (media without alt text)"
                else:
                    self.client.status_reblog(status)
                    action = "boost"
                self.log.info(f"{progress} {action}")
            else:
                self.log.warning(f"{progress} could not find post by id")

    @staticmethod
    def has_media_without_alt_text(status) -> bool:
        for media in status.get("media_attachments") or []:
            description = media.get("description")
            if not description or not description.strip():
                return True
        return False

    def fetch_rss_entries(self, url: str) -> list:
        """Fetch and parse an RSS or Atom feed without blocking indefinitely."""
        with requests.get(
            url, headers={"User-Agent": "hype RSS reader"}, timeout=RSS_FETCH_TIMEOUT
        ) as response:
            response.raise_for_status()
            payload = response.content
        parsed = feedparser.parse(payload)
        if parsed.bozo:
            if not parsed.entries:
                raise ValueError(f"Could not parse feed: {parsed.bozo_exception}")
            self.log.warning(f"RSS {url}: parser warning - {parsed.bozo_exception}")
        return parsed.entries

    def rss_seen(self) -> set:
        """Return the persistent set of article identities already posted."""
        if not hasattr(self, "_rss_seen"):
            state = self.load_state(RSS_STATE_PATH)
            seen = state.get("seen", [])
            self._rss_seen = (
                {item for item in seen if isinstance(item, str)}
                if isinstance(seen, list)
                else set()
            )
        return self._rss_seen

    def save_rss_state(self) -> bool:
        """Atomically save RSS identities, retaining the old file on failure."""
        path = RSS_STATE_PATH
        temporary_path = f"{path}.tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(temporary_path, "w") as state_file:
                json.dump({"seen": sorted(self.rss_seen())}, state_file)
            os.replace(temporary_path, path)
        except OSError as e:
            self.log.error(f"Could not save RSS state to {path} - {e}")
            return False
        return True

    @staticmethod
    def rss_article_keys(entry: dict, feed_url: str) -> set:
        """Build stable aliases so the same GUID or link is never reposted."""
        keys = set()
        for field in ("id", "guid"):
            value = str(entry.get(field) or "").strip()
            if value:
                # RSS GUIDs are only unique within their own feed.
                keys.add(f"guid:{feed_url}:{value}")
        link = str(entry.get("link") or "").strip()
        if link:
            keys.add(f"link:{urljoin(feed_url, link)}")
        if not keys:
            # Some feeds omit both GUID and link. Prefer the publication date
            # over mutable summary/update fields for a stable fallback identity.
            identity = "\0".join(
                (
                    str(entry.get("title") or ""),
                    str(entry.get("published") or entry.get("updated") or ""),
                )
            )
            if identity.strip("\0"):
                digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
                keys.add(f"hash:{feed_url}:{digest}")
        return keys

    @staticmethod
    def build_rss_post(entry: dict, feed_url: str) -> str:
        """Format an article as a public status owned by the bot account."""
        title = str(entry.get("title") or "").strip()
        link = str(entry.get("link") or "").strip()
        if link:
            link = urljoin(feed_url, link)
        if not title and not link:
            raise ValueError("RSS article has no title or link")
        if title and link:
            return f"{title}\n{link}"
        return title or link

    def check_rss_feed(self, feed):
        """Post up to the configured number of previously unseen articles."""
        try:
            entries = self.fetch_rss_entries(feed.url)
        except Exception as e:
            self.log.error(f"RSS {feed.url}: Could not fetch feed - {e}")
            return

        seen = self.rss_seen()
        pending = set()
        candidates = []
        for entry in entries or []:
            keys = self.rss_article_keys(entry, feed.url)
            if not keys:
                self.log.warning(f"RSS {feed.url}: ignoring article without identity")
                continue
            if seen.intersection(keys) or pending.intersection(keys):
                continue
            try:
                text = self.build_rss_post(entry, feed.url)
            except ValueError as e:
                self.log.warning(f"RSS {feed.url}: ignoring article - {e}")
                continue
            pending.update(keys)
            candidates.append((keys, text))

        # Feeds are normally newest first. Select the newest unseen articles,
        # then publish that batch oldest first for a readable timeline.
        for keys, text in reversed(candidates[: feed.limit]):
            try:
                self.client.status_post(text, visibility="public")
            except Exception as e:
                # Leave failed articles unseen so a later check can retry them.
                self.log.error(f"RSS {feed.url}: Could not post article - {e}")
                continue
            seen.update(keys)
            if not self.save_rss_state():
                # The in-memory set still prevents duplicates in this process;
                # stop rather than creating a larger unpersisted backlog.
                break
            self.log.info(f"RSS {feed.url}: posted article")

    def check_rss_feeds(self):
        for feed in self.config.rss_feeds:
            self.check_rss_feed(feed)

    def post_trending_tags_if_due(self, now: datetime = None):
        """Post the daily trending tags once the configured time has come."""
        settings = self.config.trending_tags
        if not settings:
            return
        now = (now or datetime.now(timezone.utc)).astimezone(settings.timezone)
        due = now.replace(
            hour=settings.hour, minute=settings.minute, second=0, microsecond=0
        )
        if not due <= now < due + TAGS_POST_WINDOW:
            return
        today = now.date().isoformat()
        if self.load_state(TAGS_STATE_PATH).get("last_posted") == today:
            return
        try:
            self.post_trending_tags(settings)
        except Exception as e:
            self.log.error(f"Could not post trending tags - {e}")
        # Remember the attempt either way, a failure is not retried every minute
        self.save_state(TAGS_STATE_PATH, {"last_posted": today})

    def post_trending_tags(self, settings):
        self.log.info("Post trending tags")
        instances = settings.instances or [
            instance.name for instance in self.config.subscribed_instances
        ]
        tags_per_instance = []
        for name in instances:
            try:
                tags_per_instance.append(
                    self.init_client(name).trending_tags(limit=20)
                )
            except Exception as e:
                self.log.error(f"{name}: Could not fetch trending tags - {e}")
        tags = self.rank_tags(
            tags_per_instance,
            datetime.now(timezone.utc),
            settings.exclude,
            TAGS_POST_SIZE,
        )
        if not tags:
            self.log.warning("No trending tags found, nothing to post")
            return
        text = self.build_tags_post(settings.title, tags, settings.footer)
        self.client.status_post(text, visibility="public")
        self.log.info(f"Posted {len(tags)} trending tags")

    @staticmethod
    def rank_tags(tags_per_instance: list, now: datetime, exclude: list, limit: int):
        """Return the most used tag names of the last 24 hours, top tag first.

        Instances report how many accounts used a tag per UTC day. Today is
        still incomplete, so yesterday is added in proportion to the part of
        the day that is still to come. Posts federate, so the same usage is
        seen by several instances: the highest count wins instead of the sum.
        """
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today = int(midnight.timestamp())
        yesterday = int((midnight - timedelta(days=1)).timestamp())
        remaining = 1 - (now - midnight) / timedelta(days=1)
        excluded = {str(tag).lstrip("#").lower() for tag in exclude or []}
        best = {}
        for tags in tags_per_instance:
            for tag in tags:
                key = tag["name"].lower()
                if key in excluded:
                    continue
                accounts = {}
                for day in tag.get("history") or []:
                    accounts[Hype.as_timestamp(day["day"])] = int(day["accounts"])
                score = accounts.get(today, 0) + accounts.get(yesterday, 0) * remaining
                if key not in best or score > best[key][0]:
                    best[key] = (score, tag["name"])
        ranked = sorted(best.values(), key=lambda entry: (-entry[0], entry[1].lower()))
        return [name for score, name in ranked[:limit] if score > 0]

    @staticmethod
    def as_timestamp(day) -> int:
        # Depending on the library version a day is a datetime or a unix timestamp
        if isinstance(day, datetime):
            if day.tzinfo is None:
                day = day.replace(tzinfo=timezone.utc)
            return int(day.timestamp())
        return int(day)

    @staticmethod
    def build_tags_post(title: str, tags: list, footer: str) -> str:
        # Top tag first: 1, 2, 3 ...
        lines = [title] if title else []
        lines += [f"{rank}: #{tag}" for rank, tag in enumerate(tags, start=1)]
        if footer:
            lines.append(footer)
        return "\n".join(lines)

    def start(self):
        self.boost()
        self.log.info(f"Schedule run every {self.config.interval} minutes")
        schedule.every(self.config.interval).minutes.do(self.boost)
        if self.config.trending_tags:
            self.log.info(f"Schedule trending tags post {self.config.trending_tags}")
            schedule.every().minute.do(self.post_trending_tags_if_due)
        for feed in self.config.rss_feeds:
            self.log.info(f"Schedule RSS feed {feed}")
            schedule.every(feed.interval).minutes.do(self.check_rss_feed, feed)
        if self.config.rss_feeds:
            # Check once at startup; subsequent checks use each feed's schedule.
            self.check_rss_feeds()
        while True:
            schedule.run_pending()
            time.sleep(1)

    def init_client(self, instance_name: str) -> Mastodon:
        secret_path = f"secrets/{instance_name}_clientcred.secret"
        if not os.path.isfile(secret_path):
            self.log.info(f"Initialize client for {instance_name}")
            Mastodon.create_app(
                instance_name,
                api_base_url=f"https://{instance_name}",
                to_file=secret_path,
            )
        else:
            self.log.info(f"Client for {instance_name} is already initialized.")
        return Mastodon(
            client_id=secret_path,
            ratelimit_method="pace",
        )
