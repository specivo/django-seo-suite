"""AI crawler presets on the robots.txt add form (internal).

The add form gets one fieldset per purpose (model training, search, user-triggered
fetches), each a list of checkboxes. Saving writes the ticked crawlers into the
managed block of the new version's content (:mod:`seo_suite.ai_crawlers`); text
outside the block is left alone. Past versions are read-only, so the presets appear
only on the add form.

A broken data file must not break the admin: it is logged, and the form works
without the presets.
"""

from __future__ import annotations

import logging

from django import forms
from django.contrib import messages
from django.utils.html import format_html
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from . import ai_crawlers
from .models import RobotsTxt

logger = logging.getLogger("seo_suite")

#: Form field name of each purpose, in display order.
PRESET_FIELDS = {
    "training": "ai_crawlers_training",
    "search": "ai_crawlers_search",
    "user": "ai_crawlers_user",
}

FIELDSET_TITLES = {
    "training": _("AI crawlers: model training"),
    "search": _("AI crawlers: AI search"),
    "user": _("AI crawlers: fetches a user asked for"),
}

FIELD_LABELS = {
    "training": _("Block these crawlers (model training)"),
    "search": _("Block these crawlers (AI search)"),
    "user": _("Block these agents (fetches a user asked for)"),
}

#: Hidden field with the ticks the add form was shown with.
SHOWN_FIELD = "ai_crawlers_shown"

#: id of the paragraph that explains the presets; every checkbox group points at it.
HOWTO_ID = "seo-ai-crawlers-howto"
HOWTO = _(
    "A ticked crawler gets a 'Disallow: /' group in a managed block at the end of the content; "
    "unticking removes it. Text outside the block is not changed. These presets only block: a "
    "crawler with a group of its own ignores the 'User-agent: *' group, so to allow a crawler, "
    "leave it unticked."
)

FIELDSET_DESCRIPTIONS = {
    "training": _(
        "The crawlers below collect pages to train AI models. Blocking them does not remove the site "
        "from search results."
    ),
    "search": _(
        "These crawlers index pages for AI search answers. Blocking one keeps the site out of that "
        "product's answers and the links in them."
    ),
    "user": _(
        "These agents fetch a page when a person asks an assistant about it. Some operators say "
        "robots.txt may not apply to them."
    ),
}


def load_presets() -> ai_crawlers.CrawlerPresets | None:
    """The crawler list, or ``None`` (logged) when the data file cannot be used."""
    try:
        return ai_crawlers.presets()
    except Exception:
        logger.exception("seo_suite: the AI crawler data file could not be loaded; presets are hidden")
        return None


class AiCrawlerCheckboxes(forms.CheckboxSelectMultiple):
    """Checkboxes in a named group; each label is the token and operator, described by the entry's details."""

    template_name = "seo_suite/forms/ai_crawler_checkboxes.html"
    option_template_name = "seo_suite/forms/ai_crawler_option.html"

    class Media:
        css = {"all": ("seo_suite/admin/ai_crawlers.css",)}

    def __init__(self, crawlers=(), new_tokens=frozenset(), attrs=None, *, group_label="", described_by=""):
        super().__init__(attrs)
        self.crawlers = {crawler.token: crawler for crawler in crawlers}
        self.new_tokens = frozenset(new_tokens)
        self.group_label = group_label
        self.described_by = described_by

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["group_label"] = self.group_label
        context["widget"]["described_by"] = self.described_by
        return context

    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        option["crawler"] = self.crawlers.get(option["value"])
        option["is_new"] = option["value"] in self.new_tokens
        if option["attrs"].get("id"):
            option["description_id"] = f"{option['attrs']['id']}_help"
            option["attrs"]["aria-describedby"] = option["description_id"]
        return option


def _block_or_none(content: str) -> ai_crawlers.ManagedBlock | None:
    try:
        return ai_crawlers.parse_block(content or "")
    except ai_crawlers.BlockError:
        return None


def _unknown_tokens(block: ai_crawlers.ManagedBlock | None, presets) -> list[str]:
    return [token for token in block.tokens if presets.get(token) is None] if block else []


def _known_lower(tokens, presets) -> set[str]:
    return {token.lower() for token in tokens if presets.get(token) is not None}


class RobotsTxtAddForm(forms.ModelForm):
    """The robots.txt add form with the AI crawler presets.

    ``ai_crawlers_shown`` carries the ticks the form was shown with in a hidden input, so
    ``clean()`` can tell a change made to the block in the text from one made with the
    checkboxes.
    """

    ai_crawlers_training = forms.MultipleChoiceField(required=False)
    ai_crawlers_search = forms.MultipleChoiceField(required=False)
    ai_crawlers_user = forms.MultipleChoiceField(required=False)
    ai_crawlers_shown = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = RobotsTxt
        fields = ("label", "site_id", "content", "note")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.preset_warnings: list[str] = []
        self.initial_warnings: list[str] = []
        self.presets = load_presets()
        if self.presets is None:
            for name in (*PRESET_FIELDS.values(), SHOWN_FIELD):
                self.fields.pop(name, None)
            return
        block = self._initial_block()
        selected = {token.lower() for token in block.tokens} if block else set()
        new_tokens = ai_crawlers.new_since(self.presets, block)
        for purpose, name in PRESET_FIELDS.items():
            crawlers = self.presets.by_purpose(purpose)
            field = self.fields[name]
            field.label = FIELD_LABELS[purpose]
            field.choices = [(crawler.token, crawler.token) for crawler in crawlers]
            field.widget = AiCrawlerCheckboxes(
                crawlers, new_tokens, group_label=str(field.label), described_by=HOWTO_ID
            )
            field.widget.choices = field.choices
            field.initial = [crawler.token for crawler in crawlers if crawler.token.lower() in selected]
        self.fields[SHOWN_FIELD].initial = " ".join(
            crawler.token for crawler in self.presets.crawlers if crawler.token.lower() in selected
        )

    def _initial_block(self) -> ai_crawlers.ManagedBlock | None:
        """The block of the content the form starts from; collects warnings about it."""
        try:
            block = ai_crawlers.parse_block(self.initial.get("content") or "")
        except ai_crawlers.BlockError as exc:
            self.initial_warnings.append(str(exc))
            return None
        if block is not None and block.hand_edited:
            self.initial_warnings.append(
                gettext("The managed AI crawler block was edited by hand; saving will rewrite it.")
            )
        self.initial_warnings += [
            gettext("%(token)s is in the managed block but no longer in the preset list; saving removes it.")
            % {"token": token}
            for token in _unknown_tokens(block, self.presets)
        ]
        return block

    def selected_tokens(self) -> list[str]:
        """The ticked tokens, in data-file order."""
        ticked = {token.lower() for name in PRESET_FIELDS.values() for token in self.cleaned_data.get(name) or ()}
        return [crawler.token for crawler in self.presets.crawlers if crawler.token.lower() in ticked]

    def _initial_ticks(self) -> set[str] | None:
        """The ticks the form was shown with (from the hidden inputs); ``None`` if not posted."""
        shown = self.data.get(self.add_prefix(SHOWN_FIELD))
        if shown is None:
            return None
        return _known_lower(shown.split(), self.presets)

    def _text_edit_error(self, block, tokens) -> bool:
        """Refuse a change to the block's crawlers made in the text while the checkboxes stayed as shown."""
        initial = self._initial_ticks()
        if initial is None:
            return False
        in_text = _known_lower(block.tokens, self.presets) if block else set()
        ticked = {token.lower() for token in tokens}
        if in_text == initial:
            return False
        if ticked != initial:  # both changed: the checkboxes win, and the user is told
            self.preset_warnings.append(
                gettext("The crawlers you changed in the block's text were replaced by the ticked checkboxes.")
            )
            return False
        self.add_error(
            "content",
            gettext(
                "The crawlers in the managed AI crawler block were changed in the text, but the block is "
                "written from the checkboxes below. Tick or untick the crawlers there, and leave the "
                "block's lines as they are."
            ),
        )
        return True

    def clean_content(self):
        content = self.cleaned_data.get("content") or ""
        from urllib.parse import unquote

        from .sitemaps.hidden import mentions_hidden

        if mentions_hidden(content) or mentions_hidden(unquote(content)):
            raise forms.ValidationError(
                gettext(
                    "This text names a hidden sitemap (SITEMAP_HIDDEN). robots.txt is public: remove the "
                    "line, and submit the hidden sitemap in the search consoles instead."
                )
            )
        return self.cleaned_data.get("content")

    def clean(self):
        cleaned = super().clean()
        if self.presets is None or "content" not in cleaned:
            return cleaned
        content = cleaned["content"] or ""
        tokens = self.selected_tokens()
        try:
            block = ai_crawlers.parse_block(content)
        except ai_crawlers.BlockError as exc:
            if tokens:
                self.add_error("content", str(exc) + " " + gettext("Fix or remove those lines, then save again."))
            return cleaned
        if (block is None and not tokens) or self._text_edit_error(block, tokens):
            return cleaned
        self.preset_warnings += [
            *ai_crawlers.block_warnings(content, tokens),
            *(
                gettext("%(token)s was removed from the managed block: it is no longer in the preset list.")
                % {"token": token}
                for token in _unknown_tokens(block, self.presets)
            ),
        ]
        cleaned["content"] = ai_crawlers.replace_block(content, tokens)
        return cleaned


class AiCrawlerPresetsMixin:
    """``RobotsTxtAdmin`` part: the add form, its fieldsets and its warnings."""

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is None:
            kwargs["form"] = RobotsTxtAddForm
        return super().get_form(request, obj, change=change, **kwargs)

    def preset_fieldsets(self) -> tuple:
        if load_presets() is None:
            return ()
        fieldsets = []
        for index, (purpose, name) in enumerate(PRESET_FIELDS.items()):
            description = format_html("<p>{}</p>", FIELDSET_DESCRIPTIONS[purpose])
            if index == 0:
                description = format_html('<p id="{}">{}</p>{}', HOWTO_ID, HOWTO, description)
            fields = (name, SHOWN_FIELD) if index == 0 else (name,)
            fieldsets.append((FIELDSET_TITLES[purpose], {"fields": fields, "description": description}))
        return tuple(fieldsets)

    def render_change_form(self, request, context, *args, **kwargs):
        # On the unbound add form only: warnings about the block it starts from.
        form = getattr(context.get("adminform"), "form", None)
        if request.method == "GET" and isinstance(form, RobotsTxtAddForm):
            for warning in form.initial_warnings:
                self.message_user(request, warning, level=messages.WARNING, fail_silently=True)
        return super().render_change_form(request, context, *args, **kwargs)

    def preset_messages(self, request, form) -> None:
        for warning in getattr(form, "preset_warnings", ()):
            self.message_user(request, warning, level=messages.WARNING)
