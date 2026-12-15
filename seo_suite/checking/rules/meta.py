"""``title.*`` and ``description.*``: the title and the meta description of indexable pages."""

from __future__ import annotations

from ..registry import Finding, Rule

FETCHED = frozenset({"render", "http"})


def _judged(page) -> bool:
    """An HTML page (or resolved metadata) that answered 200 and is not noindex."""
    return page.head is not None and page.ok and not page.noindex


def _short(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class TitleMissing(Rule):
    id = "title.missing"
    severity = "error"
    description = "An indexable page has no <title>, or an empty one."
    hint = "Give the page a title (the object's seo_title, the view, a path rule or the template)."

    def check_page(self, page, run):
        if _judged(page) and not (page.head.title or "").strip():
            yield Finding(self.id, page.url, "no title")


class TitleMultiple(Rule):
    id = "title.multiple"
    severity = "warning"
    description = "The page has more than one <title>."
    hint = "Keep one <title>: usually the template has one and {% seo_head %} adds another."
    modes = FETCHED

    def check_page(self, page, run):
        if page.head is not None and len(page.head.titles) > 1:
            yield Finding(self.id, page.url, f"{len(page.head.titles)} titles", detail={"titles": page.head.titles[:5]})


class _Duplicate(Rule):
    """Same folded value on two or more indexable pages (stored per page, grouped at the end)."""

    field = ""
    label = ""

    def value(self, page) -> str | None:
        raise NotImplementedError

    def check_page(self, page, run):
        if page.indexable and page.head is not None:
            value = (self.value(page) or "").strip()
            if value:
                run.store(self.id, value, page.url)
        return ()

    def finish(self, run):
        for group in run.duplicates(self.id):
            for url in group.urls:
                others = [other for other in group.urls if other != url]
                yield Finding(
                    self.id, url, f"same {self.label} on {group.count:,} indexable URLs",
                    detail={"count": group.count, "examples": others},
                )  # fmt: skip


class TitleDuplicate(_Duplicate):
    id = "title.duplicate"
    severity = "warning"
    description = "Two or more indexable pages have the same title."
    hint = "Give each page a title of its own (include what makes the page different)."
    label = "title"

    def value(self, page):
        return page.head.title


class _Length(Rule):
    bounds_name = ""
    label = ""

    def value(self, page) -> str | None:
        raise NotImplementedError

    def check_page(self, page, run):
        if not page.indexable or page.head is None:
            return
        value = (self.value(page) or "").strip()
        if not value:
            return
        low, high = getattr(run.settings, self.bounds_name)
        if not low <= len(value) <= high:
            yield Finding(
                self.id, page.url, f"{self.label} has {len(value)} characters (expected {low}-{high}): {_short(value)}",
                detail={"length": len(value), "bounds": [low, high]},
            )  # fmt: skip


class TitleLength(_Length):
    id = "title.length"
    severity = "info"
    description = "The title is shorter or longer than CHECKS['TITLE_LENGTH']."
    hint = "Search engines cut long titles by pixel width; very short ones say little."
    bounds_name = "title_length"
    label = "title"

    def value(self, page):
        return page.head.title


class DescriptionMissing(Rule):
    id = "description.missing"
    severity = "info"
    description = "An indexable page has no meta description."
    hint = "Optional: write one, or search engines build the snippet from the page text."

    def check_page(self, page, run):
        if page.indexable and page.head is not None and not (page.head.description or "").strip():
            yield Finding(self.id, page.url, "no meta description")


class DescriptionDuplicate(_Duplicate):
    id = "description.duplicate"
    severity = "info"
    description = "Two or more indexable pages have the same meta description."
    hint = "Describe each page on its own, or leave it out so search engines build a snippet."
    label = "description"

    def value(self, page):
        return page.head.description


class DescriptionLength(_Length):
    id = "description.length"
    severity = "info"
    description = "The meta description is shorter or longer than CHECKS['DESCRIPTION_LENGTH']."
    hint = "Snippets are cut by pixel width; very short descriptions are often replaced."
    bounds_name = "description_length"
    label = "description"

    def value(self, page):
        return page.head.description


RULES = (
    TitleMissing(), TitleMultiple(), TitleDuplicate(), TitleLength(),
    DescriptionMissing(), DescriptionDuplicate(), DescriptionLength(),
)  # fmt: skip
