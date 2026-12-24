from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from notion_client import Client

from .blocks import FocusBlock
from .config import NotionFieldsConfig


def block_dedup_key(app: str, start_utc: datetime) -> tuple[str, str]:
    """Cross-run idempotency key for a Time Log entry: (lowercased app, UTC
    start truncated to the minute). UTC — not local — so the key survives a
    config `timezone` change: a past entry was written with its then-current
    offset, but the underlying instant is invariant. Used to dedup `--since`
    backfills against Notion's actual contents (signature-based state dedup
    only covers a short prune window).

    The key is not unique: a row is a cluster of pieces (`cluster_blocks`) whose
    first piece may last seconds, so two activities of one app can start in the
    same minute. Title is still left out of it, because a merge outside
    aw-notion may rewrite a row's title and the entry would come back as a
    duplicate. `match_existing_rows` resolves shared keys instead."""
    minute = start_utc.astimezone(UTC).replace(second=0, microsecond=0)
    return ((app or "").lower(), minute.isoformat())


def entry_title(block: FocusBlock) -> str:
    return block.title[:100]


@dataclass(frozen=True)
class ExistingRow:
    """A Time Log row already in Notion, as far as dedup needs it."""

    page_id: str
    key: tuple[str, str]
    title: str


def match_existing_rows(
    blocks: list[FocusBlock],
    rows: list[ExistingRow],
    known_pages: dict[str, str | None],
) -> dict[str, str]:
    """Find which of `blocks` are in Notion already: {block signature: page id}.

    `known_pages` maps the signatures in local state to their page ids. A row
    stands for one block only: rows of blocks known from state are taken, and
    each row left goes to a block with its key, by title first. A title match is
    not required, since a merge outside aw-notion may have rewritten it."""
    unknown = [b for b in blocks if b.signature() not in known_pages]
    taken = {known_pages.get(b.signature()) for b in blocks}
    free = [r for r in rows if r.page_id not in taken]
    matched: dict[str, str] = {}
    for by_title in (True, False):
        for block in unknown:
            if block.signature() in matched:
                continue
            key = block_dedup_key(block.app, block.start_utc)
            for row in free:
                if row.key == key and (not by_title or row.title == entry_title(block)):
                    matched[block.signature()] = row.page_id
                    free.remove(row)
                    break
    return matched


class NotionTimeLogClient:
    def __init__(
        self,
        token: str,
        db_id: str,
        fields: NotionFieldsConfig | None = None,
    ):
        self.client = Client(auth=token)
        self.db_id = db_id
        self.fields = fields or NotionFieldsConfig()
        self._ds_id: str | None = None

    def create_entry(self, block: FocusBlock, tz: ZoneInfo) -> str:
        title = entry_title(block)
        f = self.fields

        properties: dict = {
            f.entry: {"title": [{"text": {"content": title}}]},
            f.start: {"date": {"start": block.start_local(tz).isoformat()}},
            f.end: {"date": {"start": block.end_local(tz).isoformat()}},
            f.duration_minutes: {"number": block.active_minutes()},
            f.app: {"select": {"name": block.app}},
            f.sorted: {"checkbox": False},
        }
        if block.url:
            # Notion URL property is capped at 2000 chars; OAuth/redirect URLs
            # frequently exceed this (state + nested redirect tokens). Truncate
            # rather than fail the whole batch.
            properties[f.url] = {"url": block.url[:2000]}
        if f.note and block.note:
            properties[f.note] = {"rich_text": [{"text": {"content": block.note[:2000]}}]}

        response = self.client.pages.create(
            parent={"database_id": self.db_id},
            properties=properties,
        )
        return response["id"]

    def _timelog_data_source_id(self) -> str:
        """Resolve (and cache) the Time Log data source under the configured
        database. The Notion 2025-09-03 API queries data sources, not databases;
        a single-source DB (the Time Log) has exactly one."""
        if self._ds_id is None:
            db = self.client.databases.retrieve(database_id=self.db_id)
            sources = db.get("data_sources") or []
            if not sources:
                raise RuntimeError(f"database {self.db_id} has no data sources to query")
            self._ds_id = sources[0]["id"]
        return self._ds_id

    def fetch_existing_rows(self, start_utc: datetime) -> list[ExistingRow]:
        """Return every Time Log entry whose Start is on/after `start_utc`.
        Lets `--since`/initial backfills skip entries that already exist in
        Notion even when their signatures have been pruned from local state.
        Read-only; paginates the full window."""
        f = self.fields
        rows: list[ExistingRow] = []
        ds_id = self._timelog_data_source_id()
        cursor: str | None = None
        while True:
            kwargs: dict = {
                "filter": {
                    "property": f.start,
                    "date": {"on_or_after": start_utc.astimezone(UTC).isoformat()},
                },
                "page_size": 100,
            }
            if cursor:
                kwargs["start_cursor"] = cursor
            resp = self.client.data_sources.query(ds_id, **kwargs)
            for page in resp.get("results", []):
                props = page.get("properties", {})
                app = (((props.get(f.app) or {}).get("select")) or {}).get("name") or ""
                start_raw = (((props.get(f.start) or {}).get("date")) or {}).get("start")
                if not start_raw:
                    continue
                dt = datetime.fromisoformat(start_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                title_parts = (props.get(f.entry) or {}).get("title") or []
                title = "".join(part.get("plain_text") or "" for part in title_parts)
                rows.append(ExistingRow(page["id"], block_dedup_key(app, dt), title))
            if not resp.get("has_more"):
                break
            cursor = resp.get("next_cursor")
        return rows
