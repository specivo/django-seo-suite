"""AI crawler presets: the data file, the managed block, the admin form, the command, the check."""

import copy
import datetime
import json
from importlib import resources
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core import checks
from django.core.management import call_command
from django.test import Client

from seo_suite import ai_crawlers, robots_match
from seo_suite import checks as seo_checks
from seo_suite.ai_crawlers import (
    BEGIN,
    END,
    BlockError,
    PresetsDataError,
    block_warnings,
    load_presets,
    parse_block,
    presets,
    render_block,
    replace_block,
)
from seo_suite.models import RobotsTxt

ADD_URL = "/admin/seo_suite/robotstxt/add/"


def _raw_data():
    text = resources.files("seo_suite").joinpath("data", "ai_crawlers.json").read_text(encoding="utf-8")
    return json.loads(text)


# ---------------------------------------------------------------------- data file


class TestDataFile:
    def test_shipped_file_loads(self):
        data = presets()
        assert data.schema == 1
        assert data.crawlers
        assert {crawler.purpose for crawler in data.crawlers} == set(ai_crawlers.PURPOSES)

    def test_shipped_entries_are_complete(self):
        for crawler in presets().crawlers:
            assert crawler.source.startswith("https://")
            assert crawler.note
            assert crawler.last_reviewed <= presets().reviewed
            assert crawler.added <= crawler.last_reviewed

    def test_product_tokens_are_marked(self):
        data = presets()
        assert data.get("google-extended").kind == "product-token"
        assert data.get("Applebot-Extended").kind == "product-token"
        assert data.get("GPTBot").kind == "crawler"

    def test_one_switch_per_crawler_not_per_operator(self):
        # GPTBot, OAI-SearchBot and ChatGPT-User do different things.
        purposes = {presets().get(token).purpose for token in ("GPTBot", "OAI-SearchBot", "ChatGPT-User")}
        assert purposes == {"training", "search", "user"}

    @pytest.mark.parametrize("token", ["GPT Bot", "GPTBot\nDisallow: /", "bot:1", "", "*"])
    def test_bad_token_fails(self, token):
        data = _raw_data()
        data["crawlers"][0]["token"] = token
        with pytest.raises(PresetsDataError, match="token"):
            load_presets(data)

    def test_unknown_purpose_fails(self):
        data = _raw_data()
        data["crawlers"][0]["purpose"] = "advertising"
        with pytest.raises(PresetsDataError, match="purpose"):
            load_presets(data)

    @pytest.mark.parametrize("source", [None, "", "http://example.com/", "javascript:alert(1)"])
    def test_missing_or_unsafe_source_fails(self, source):
        data = _raw_data()
        if source is None:
            del data["crawlers"][0]["source"]
        else:
            data["crawlers"][0]["source"] = source
        with pytest.raises(PresetsDataError, match="source"):
            load_presets(data)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("kind", "robot"),
            ("honours_robots", 1),
            ("honours_robots", False),
            ("last_reviewed", "15/12/2026"),
            ("added", None),
            ("unverified", ["token"]),
            ("operator", ""),
        ],
    )
    def test_other_bad_fields_fail(self, key, value):
        data = _raw_data()
        data["crawlers"][0][key] = value
        with pytest.raises(PresetsDataError, match=key):
            load_presets(data)

    def test_duplicate_token_fails(self):
        data = _raw_data()
        twin = copy.deepcopy(data["crawlers"][0])
        twin["token"] = twin["token"].upper()
        data["crawlers"].append(twin)
        with pytest.raises(PresetsDataError, match="twice"):
            load_presets(data)

    @pytest.mark.parametrize("data", [[], {"schema": 2}, {"schema": 1, "crawlers": []}])
    def test_bad_shape_fails(self, data):
        with pytest.raises(PresetsDataError):
            load_presets(data)


# ---------------------------------------------------------------------- managed block


def _block(*tokens, newline="\n"):
    return render_block(tokens, newline=newline)


class TestBlock:
    def test_render(self):
        text = render_block(["GPTBot", "Google-Extended"], data_date=datetime.date(2026, 1, 2))
        assert text == (
            f"{BEGIN} (managed: edit in the admin presets; data 2026-01-02)\n"
            "User-agent: GPTBot\nDisallow: /\n\nUser-agent: Google-Extended\nDisallow: /\n"
            f"{END}\n"
        )

    def test_render_nothing(self):
        assert render_block([]) == ""

    def test_render_refuses_bad_token(self):
        with pytest.raises(ValueError):
            render_block(["GPTBot\nAllow: /"])

    def test_insert_at_end(self):
        content = "User-agent: *\nDisallow: /private/\n"
        result = replace_block(content, ["GPTBot"])
        assert result == content + "\n" + _block("GPTBot")

    def test_insert_into_empty_and_unterminated_content(self):
        assert replace_block("", ["GPTBot"]) == _block("GPTBot")
        assert replace_block("User-agent: *", ["GPTBot"]) == "User-agent: *\n\n" + _block("GPTBot")

    def test_replace_in_place(self):
        before, after = "User-agent: *\nAllow: /\n\n", "\n# hand-written tail\nUser-agent: x\nDisallow: /y\n"
        content = before + _block("GPTBot") + after
        result = replace_block(content, ["GPTBot", "CCBot"])
        assert result == before + _block("GPTBot", "CCBot") + after

    def test_remove_when_nothing_ticked(self):
        before, after = "User-agent: *\nAllow: /\n\n", "# tail\n"
        assert replace_block(before + _block("GPTBot") + after, []) == before + after

    def test_remove_then_add_is_stable(self):
        content = "User-agent: *\nAllow: /\n"
        once = replace_block(content, ["GPTBot"])
        assert replace_block(replace_block(once, []), ["GPTBot"]) == once

    def test_no_block_and_nothing_ticked_changes_nothing(self):
        content = "User-agent: *\r\nAllow: /"
        assert replace_block(content, []) is content

    def test_outside_text_byte_identical(self):
        before = "\ufeffUser-agent: *  \t\nDisallow: /a # x\n\n\n"
        after = "\nSitemap: https://example.com/s.xml\n   \n"
        content = before + _block("ClaudeBot") + after
        result = replace_block(content, ["GPTBot"])
        assert result.startswith(before)
        assert result.endswith(after)

    def test_crlf_content(self):
        content = "User-agent: *\r\nDisallow: /x\r\n"
        result = replace_block(content, ["GPTBot"])
        assert result == content + "\r\n" + _block("GPTBot", newline="\r\n")
        assert "\n" not in result.replace("\r\n", "")
        block = parse_block(result)
        assert block.tokens == ("GPTBot",)
        assert not block.hand_edited
        assert replace_block(result, []) == content

    def test_block_on_last_line_without_line_break(self):
        content = "User-agent: *\nAllow: /\n\n" + _block("GPTBot").rstrip("\n")
        block = parse_block(content)
        assert block.tokens == ("GPTBot",)
        assert not block.hand_edited

    def test_parse(self):
        content = "User-agent: *\nAllow: /\n\n" + _block("GPTBot", "CCBot")
        block = parse_block(content)
        assert block.tokens == ("GPTBot", "CCBot")
        assert block.data_date == presets().reviewed
        assert content[block.start : block.end] == _block("GPTBot", "CCBot")
        assert not block.hand_edited

    def test_no_block(self):
        assert parse_block("User-agent: *\nAllow: /\n") is None

    @pytest.mark.parametrize(
        "edit",
        [
            lambda b: b.replace("Disallow: /\n", "Disallow: /private/\n", 1),
            lambda b: b.replace("User-agent: CCBot", "User-agent: CCBot\nAllow: /public/"),
            lambda b: b.replace("\n\n", "\n"),
            lambda b: b.replace(" data 2026", " 2026"),
        ],
    )
    def test_hand_edited_block_detected(self, edit):
        block = parse_block(edit(_block("GPTBot", "CCBot")))
        assert block.hand_edited
        assert "GPTBot" in block.tokens

    @pytest.mark.parametrize(
        "content",
        [
            f"{BEGIN}\nUser-agent: GPTBot\n",
            f"User-agent: GPTBot\n{END}\n",
            f"{END}\n{BEGIN}\n",
            _block("GPTBot") + _block("CCBot"),
        ],
    )
    def test_damaged_markers(self, content):
        with pytest.raises(BlockError):
            parse_block(content)
        with pytest.raises(BlockError):
            replace_block(content, ["GPTBot"])

    def test_block_blocks_only_the_ticked_crawlers(self):
        content = replace_block("User-agent: *\nAllow: /\n", ["GPTBot", "Google-Extended"])
        assert not robots_match.is_allowed(content, "GPTBot", "/page")
        assert not robots_match.is_allowed(content, "google-extended", "/")
        assert robots_match.is_allowed(content, "OAI-SearchBot", "/page")
        assert robots_match.is_allowed(content, "Googlebot", "/page")


class TestBlockEdgeCases:
    """Cases found in review."""

    def test_impossible_date_counts_as_hand_edited(self):
        block = parse_block(_block("GPTBot").replace(presets().reviewed.isoformat(), "2026-02-30"))
        assert block.hand_edited and block.data_date is None

    def test_tick_then_untick_gives_the_text_back(self):
        cases = {
            "User-agent: *\nDisallow: /a\n": "User-agent: *\nDisallow: /a\n",
            "User-agent: *\nDisallow: /a": "User-agent: *\nDisallow: /a\n",  # gains its last line break
            "x\r\n": "x\r\n",
            "x\ry\r": "x\ry\r",
        }
        for content, expected in cases.items():
            assert replace_block(replace_block(content, ["GPTBot"]), []) == expected

    def test_mixed_line_endings_follow_the_block(self):
        content = "User-agent: *\r\nDisallow: /a\n\n" + _block("GPTBot")
        block = parse_block(content)
        assert not block.hand_edited and block.newline == "\n"
        assert replace_block(content, ["GPTBot", "CCBot"]).endswith(_block("GPTBot", "CCBot"))

    def test_cr_only_content(self):
        result = replace_block("User-agent: *\rDisallow: /a\r", ["GPTBot"])
        assert result == "User-agent: *\rDisallow: /a\r\r" + _block("GPTBot", newline="\r")
        assert parse_block(result).tokens == ("GPTBot",)

    def test_other_unicode_line_breaks_are_not_line_ends(self):
        # RFC 9309: CR, LF, CRLF only. U+0085 inside a line keeps it one line.
        assert parse_block(f"x\x85{BEGIN}\n") is None

    def test_marker_needs_a_word_boundary(self):
        assert parse_block("# BEGIN seo_suite ai-crawlers-old\n# END seo_suite ai-crawlers-old\n") is None

    def test_token_with_trailing_newline_is_refused(self):
        assert not ai_crawlers.TOKEN_RE.fullmatch("GPTBot\n")
        with pytest.raises(ValueError):
            render_block(["GPT\nBot"])

    def test_boolean_schema_is_refused(self):
        data = _raw_data()
        data["schema"] = True
        with pytest.raises(PresetsDataError):
            load_presets(data)

    def test_unverified_must_hold_names(self):
        data = _raw_data()
        data["crawlers"][0]["unverified"] = [[1]]
        with pytest.raises(PresetsDataError):
            load_presets(data)

    def test_unreadable_file_is_a_data_error(self, monkeypatch):
        class Missing:
            def joinpath(self, *parts):
                return self

            def read_text(self, **kwargs):
                raise FileNotFoundError("ai_crawlers.json")

        monkeypatch.setattr(ai_crawlers.resources, "files", lambda package: Missing())
        ai_crawlers.presets.cache_clear()
        try:
            with pytest.raises(PresetsDataError, match="cannot be read"):
                presets()
        finally:
            monkeypatch.undo()
            ai_crawlers.presets.cache_clear()


class TestBlockWarnings:
    def test_clean_content_has_none(self):
        content = "User-agent: *\nDisallow: /private/\n\n" + _block("GPTBot")
        assert block_warnings(content, ["GPTBot"]) == []

    def test_hand_edited(self):
        content = _block("GPTBot").replace("Disallow: /", "Disallow: /x")
        assert any("edited by hand" in w for w in block_warnings(content, ["GPTBot"]))

    def test_conflicting_hand_written_group(self):
        content = "User-agent: gptbot\nAllow: /\n\n" + _block("GPTBot")
        warnings = block_warnings(content, ["GPTBot"])
        assert any("also names GPTBot" in w for w in warnings)
        # Not a false alarm: the combined groups really let GPTBot in.
        assert robots_match.is_allowed(replace_block(content, ["GPTBot"]), "GPTBot", "/")

    def test_hand_written_group_for_an_unticked_crawler_is_fine(self):
        assert block_warnings("User-agent: CCBot\nAllow: /\n", ["GPTBot"]) == []

    def test_dangling_user_agent_before_the_block(self):
        content = "User-agent: *\nAllow: /\n\nUser-agent: Googlebot\n\n" + _block("GPTBot")
        assert any("Googlebot" in w and "joins the first" in w for w in block_warnings(content, ["GPTBot"]))
        # The warning is real: Googlebot is now blocked too.
        assert not robots_match.is_allowed(content, "Googlebot", "/")

    def test_rules_right_after_the_block(self):
        content = _block("GPTBot") + "Disallow: /tmp/\n"
        assert any("join the last" in w for w in block_warnings(content, ["GPTBot"]))

    def test_nothing_ticked_reports_only_the_edit(self):
        assert block_warnings("User-agent: GPTBot\nAllow: /\n", []) == []


# ---------------------------------------------------------------------- admin


def _superuser_client():
    client = Client()
    client.force_login(get_user_model().objects.create_superuser("admin", "admin@example.com", "pw"))
    return client


def _staff_client(*codenames):
    from django.contrib.auth.models import Permission

    user = get_user_model().objects.create_user("staff", "staff@example.com", "pw", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(content_type__app_label="seo_suite", codename__in=codenames))
    client = Client()
    client.force_login(user)
    return client


def _publish(content, site_id=None):
    row = RobotsTxt.objects.create(content=content, site_id=site_id)
    row.activate()
    return row


def _post(client, content, **ticks):
    data = {"label": "", "site_id": "", "content": content, "note": ""}
    for purpose, tokens in ticks.items():
        data[f"ai_crawlers_{purpose}"] = tokens
    return client.post(ADD_URL, data, follow=True)


@pytest.mark.django_db
class TestAdmin:
    def test_add_form_lists_presets_by_purpose(self):
        resp = _superuser_client().get(ADD_URL)
        html = resp.content.decode()
        assert resp.status_code == 200
        for purpose in ai_crawlers.PURPOSES:
            assert f'name="ai_crawlers_{purpose}"' in html
        assert "AI crawlers: model training" in html
        assert 'rel="noopener noreferrer"' in html
        assert "https://developers.openai.com/api/docs/bots" in html
        assert "(opens in a new tab)" in html

    def test_accessible_grouping_and_descriptions(self):
        html = _superuser_client().get(ADD_URL).content.decode()
        # Each checkbox list is a named group that points at the explanation.
        assert 'role="group" aria-label="Block these crawlers (model training)"' in html
        assert 'aria-label="Block these crawlers (AI search)"' in html
        assert html.count('aria-describedby="seo-ai-crawlers-howto"') == 3
        assert html.count('id="seo-ai-crawlers-howto"') == 1
        # Each checkbox is described by its own note, not by the link and date.
        assert 'aria-describedby="id_ai_crawlers_training_0_help"' in html
        assert '<span id="id_ai_crawlers_training_0_help">' in html
        assert "seo_suite/admin/ai_crawlers.css" in html

    def test_add_form_pre_ticks_from_the_live_block(self):
        _publish("User-agent: *\nAllow: /\n\n" + _block("GPTBot", "PerplexityBot"))
        resp = _superuser_client().get(ADD_URL)
        form = resp.context["adminform"].form
        assert form["ai_crawlers_training"].initial == ["GPTBot"]
        assert form["ai_crawlers_search"].initial == ["PerplexityBot"]
        assert form["ai_crawlers_user"].initial == []

    def test_save_publishes_one_version_with_the_block(self):
        live = _publish("User-agent: *\nDisallow: /private/\n")
        resp = _post(
            _superuser_client(),
            "User-agent: *\r\nDisallow: /private/",
            training=["GPTBot", "Google-Extended"],
            user=["ChatGPT-User"],
        )
        assert resp.status_code == 200
        assert RobotsTxt.objects.count() == 2
        new = RobotsTxt.objects.get(is_active=True)
        assert new.pk != live.pk
        assert parse_block(new.content).tokens == ("GPTBot", "Google-Extended", "ChatGPT-User")
        assert new.content.startswith("User-agent: *\r\nDisallow: /private/\r\n\r\n")
        assert Client().get("/robots.txt").content.decode().count("Disallow: /") == 4

    def test_unticking_everything_removes_the_block(self):
        _publish("User-agent: *\nAllow: /\n\n" + _block("GPTBot"))
        _post(_superuser_client(), "User-agent: *\nAllow: /\n\n" + _block("GPTBot"))
        # The block goes, and so does the blank line that adding it put before it.
        assert RobotsTxt.objects.get(is_active=True).content == "User-agent: *\nAllow: /\n"

    def test_no_ticks_and_no_block_leaves_content_alone(self):
        _post(_superuser_client(), "User-agent: *\nAllow: /")
        assert RobotsTxt.objects.get(is_active=True).content == "User-agent: *\nAllow: /"

    def test_hand_edited_block_warns_on_the_form_and_after_saving(self):
        edited = _block("GPTBot").replace("Disallow: /", "Disallow: /x")
        _publish(edited)
        client = _superuser_client()
        assert "edited by hand" in client.get(ADD_URL).content.decode()
        resp = _post(client, edited, training=["GPTBot"])
        assert "edited by hand" in resp.content.decode()
        assert not parse_block(RobotsTxt.objects.get(is_active=True).content).hand_edited

    def test_conflicting_group_warns_after_saving(self):
        resp = _post(_superuser_client(), "User-agent: GPTBot\nAllow: /", training=["GPTBot"])
        assert "also names GPTBot" in resp.content.decode()

    def test_damaged_markers_refuse_a_ticked_save(self):
        resp = _post(_superuser_client(), f"{BEGIN}\nUser-agent: GPTBot", training=["GPTBot"])
        assert "markers are damaged" in resp.content.decode()
        assert not RobotsTxt.objects.exists()

    def test_damaged_markers_with_nothing_ticked_save_as_written(self):
        _post(_superuser_client(), f"{BEGIN}\nUser-agent: GPTBot")
        assert RobotsTxt.objects.get().content == f"{BEGIN}\nUser-agent: GPTBot"

    def test_unknown_token_in_block_warns_and_is_dropped(self):
        content = render_block(["GPTBot", "OldBot"])
        _publish(content)
        client = _superuser_client()
        assert "OldBot is in the managed block" in client.get(ADD_URL).content.decode()
        resp = _post(client, content, training=["GPTBot"])
        assert "OldBot was removed from the managed block" in resp.content.decode()
        assert parse_block(RobotsTxt.objects.get(is_active=True).content).tokens == ("GPTBot",)

    def test_entries_newer_than_the_block_are_marked_new(self):
        _publish(render_block(["GPTBot"], data_date=datetime.date(2020, 1, 1)))
        html = _superuser_client().get(ADD_URL).content.decode()
        assert "seo-ai-crawler-new" in html
        assert "New: added to the list since the block was last saved" in html
        # GPTBot is in the block, so it is not "new".
        assert "<strong>GPTBot</strong> (OpenAI)</label>" in html

    def test_impossible_date_in_live_block_does_not_break_the_form(self):
        _publish(_block("GPTBot").replace(presets().reviewed.isoformat(), "2026-02-30"))
        resp = _superuser_client().get(ADD_URL)
        assert resp.status_code == 200
        assert "edited by hand" in resp.content.decode()

    def _hidden_initial(self, **ticks):
        return {"ai_crawlers_shown": " ".join(token for tokens in ticks.values() for token in tokens)}

    def test_crawlers_changed_in_the_text_only_are_refused(self):
        content = "User-agent: *\nAllow: /\n\n" + _block("GPTBot")
        _publish(content)
        edited = "User-agent: *\nAllow: /\n\n" + _block("GPTBot", "ClaudeBot")
        data = {"label": "", "site_id": "", "content": edited, "note": "", "ai_crawlers_training": ["GPTBot"]}
        data.update(self._hidden_initial(training=["GPTBot"]))
        resp = _superuser_client().post(ADD_URL, data)
        assert resp.status_code == 200
        assert "were changed in the text" in resp.content.decode()
        assert RobotsTxt.objects.count() == 1

    def test_block_added_by_hand_with_nothing_ticked_is_refused(self):
        data = {"label": "", "site_id": "", "content": _block("GPTBot"), "note": "", "ai_crawlers_shown": ""}
        resp = _superuser_client().post(ADD_URL, data)
        assert "were changed in the text" in resp.content.decode()
        assert not RobotsTxt.objects.exists()

    def test_checkboxes_win_when_both_changed(self):
        content = "User-agent: *\nAllow: /\n\n" + _block("GPTBot")
        _publish(content)
        edited = "User-agent: *\nAllow: /\n\n" + _block("GPTBot", "ClaudeBot")
        data = {"label": "", "site_id": "", "content": edited, "note": "", "ai_crawlers_training": ["CCBot"]}
        data.update(self._hidden_initial(training=["GPTBot"]))
        resp = _superuser_client().post(ADD_URL, data, follow=True)
        assert parse_block(RobotsTxt.objects.get(is_active=True).content).tokens == ("CCBot",)
        assert "were replaced by the ticked checkboxes" in resp.content.decode()

    def test_hidden_initial_inputs_are_rendered(self):
        _publish(_block("GPTBot"))
        html = _superuser_client().get(ADD_URL).content.decode()
        assert 'name="ai_crawlers_shown" value="GPTBot"' in html

    def test_invalid_choice_is_refused(self):
        resp = _post(_superuser_client(), "User-agent: *", training=["EvilBot\nAllow: /"])
        assert "Select a valid choice" in resp.content.decode()
        assert not RobotsTxt.objects.exists()

    def test_past_versions_show_no_presets(self):
        row = _publish("User-agent: *\nAllow: /\n")
        resp = _superuser_client().get(f"/admin/seo_suite/robotstxt/{row.pk}/change/")
        assert resp.status_code == 200
        assert "ai_crawlers_training" not in resp.content.decode()

    def test_view_only_user_cannot_reach_the_form(self):
        client = _staff_client("view_robotstxt")
        assert client.get(ADD_URL).status_code == 403
        assert _post(client, "User-agent: *", training=["GPTBot"]).status_code == 403
        assert not RobotsTxt.objects.exists()

    def test_broken_data_file_hides_presets_and_keeps_the_form(self, monkeypatch, caplog):
        content = "User-agent: *\nAllow: /\n\n" + _block("GPTBot")

        def broken():
            raise PresetsDataError("broken")

        monkeypatch.setattr(ai_crawlers, "presets", broken)
        client = _superuser_client()
        resp = client.get(ADD_URL)
        assert resp.status_code == 200
        assert "ai_crawlers_training" not in resp.content.decode()
        assert "AI crawler data file could not be loaded" in caplog.text
        _post(client, content)
        assert RobotsTxt.objects.get().content == content.rstrip("\n")


# ---------------------------------------------------------------------- command


def _run(*args):
    out, err = StringIO(), StringIO()
    from seo_suite.management.commands.seo_robots_presets import Command

    command = Command(stdout=out, stderr=err)
    call_command(command, *args)
    return command.exit_code, out.getvalue(), err.getvalue()


@pytest.mark.django_db
class TestCommand:
    def test_list_is_the_default(self):
        code, out, _ = _run()
        assert code == 0
        assert "GPTBot" in out and "OpenAI" in out and "training" in out
        assert _run("--list")[1] == out

    def test_verbosity_zero_is_silent(self):
        assert _run("--verbosity", "0") == (0, "", "")

    def test_check_clean(self):
        _publish("User-agent: *\nAllow: /\n\n" + _block("GPTBot"))
        code, out, _ = _run("--check")
        assert code == 0
        assert "no findings" in out

    def test_check_without_a_file(self):
        assert _run("--check")[0] == 0

    def test_check_findings(self):
        _publish(render_block(["GPTBot", "OldBot"]).replace("Disallow: /\n", "Disallow: /x\n", 1))
        code, out, _ = _run("--check")
        assert code == 1
        assert "OldBot" in out and "edited by hand" in out

    def test_check_damaged_markers(self):
        _publish(f"{BEGIN}\n")
        assert _run("--check")[0] == 1

    def test_check_stale_data(self, monkeypatch):
        monkeypatch.setattr(ai_crawlers, "_today", lambda: presets().reviewed + datetime.timedelta(days=400))
        code, out, _ = _run("--check")
        assert code == 0  # a note, like the Info check, so cron and CI keep passing
        assert "more than a year ago" in out

    def test_check_site_falls_back_to_the_all_sites_file(self):
        _publish(render_block(["OldBot"]))
        code, out, _ = _run("--check", "--site", "3")
        assert code == 1
        _publish("User-agent: *\n")
        code, out, _ = _run("--check", "--site", "3")
        assert "for all sites (served to site 3, which has no file of its own)" in out

    @pytest.mark.parametrize(
        "args", [("--dry-run",), ("--check", "--dry-run"), ("--site", "2"), ("--list", "--site", "2")]
    )
    def test_options_that_do_nothing_are_usage_errors(self, args):
        from django.core.management import CommandError

        with pytest.raises(CommandError):
            _run(*args)

    def test_unreadable_data_file_fails_cleanly(self, monkeypatch):
        def broken():
            raise FileNotFoundError("ai_crawlers.json")

        monkeypatch.setattr(ai_crawlers, "presets", broken)
        code, _, err = _run("--list")
        assert code == 1 and "cannot be used" in err

    def test_check_mentions_new_entries_without_failing(self):
        _publish(render_block(["GPTBot"], data_date=datetime.date(2020, 1, 1)))
        code, out, _ = _run("--check")
        assert "added to the presets after this block" in out
        # The old date makes the block differ from a fresh render only in the date: not hand-edited.
        assert code == 0

    def _outdated(self, site_id=None):
        return _publish("User-agent: *\nAllow: /\n\n" + render_block(["GPTBot", "OldBot"]), site_id=site_id)

    def test_refresh_dry_run_changes_nothing(self):
        row = self._outdated()
        code, out, _ = _run("--refresh", "--dry-run")
        assert code == 0
        assert "-User-agent: OldBot" in out and "Dry run" in out
        assert list(RobotsTxt.objects.values_list("pk", flat=True)) == [row.pk]

    def test_refresh_publishes_once_then_is_a_no_op(self):
        old = self._outdated()
        code, out, _ = _run("--refresh")
        assert code == 0 and "Published robots.txt v2" in out
        new = RobotsTxt.objects.get(is_active=True)
        assert new.pk != old.pk
        assert parse_block(new.content).tokens == ("GPTBot",)
        assert new.content.startswith("User-agent: *\nAllow: /\n\n")
        assert new.created_by == "seo_robots_presets"
        code, out, _ = _run("--refresh")
        assert code == 0 and "current; nothing to do" in out
        assert RobotsTxt.objects.count() == 2

    def test_refresh_only_touches_its_scope(self):
        global_row = self._outdated()
        site_row = self._outdated(site_id=2)
        assert _run("--refresh", "--site", "2")[0] == 0
        global_row.refresh_from_db()
        assert global_row.is_active
        assert RobotsTxt.objects.get(is_active=True, site_id=2).pk != site_row.pk
        # A site with no file of its own: nothing to refresh, no site copy made.
        assert _run("--refresh", "--site", "5")[0] == 0
        assert not RobotsTxt.objects.filter(site_id=5).exists()

    def test_refresh_nothing_to_do(self):
        assert _run("--refresh")[0] == 0  # no file
        _publish("User-agent: *\nAllow: /\n")
        assert _run("--refresh")[0] == 0  # no block
        assert RobotsTxt.objects.count() == 1

    def test_refresh_damaged_markers_fails(self):
        _publish(f"{BEGIN}\n")
        code, _, err = _run("--refresh")
        assert code == 1 and "damaged" in err
        assert RobotsTxt.objects.count() == 1

    def test_refresh_killed_midway_leaves_the_live_file_then_reruns(self, monkeypatch):
        from django.db import OperationalError

        old = self._outdated()
        real_activate = RobotsTxt.activate

        def killed(self, *args, **kwargs):
            raise OperationalError("connection lost")

        monkeypatch.setattr(RobotsTxt, "activate", killed)
        code, _, err = _run("--refresh")
        assert code == 1 and "nothing was published" in err
        assert list(RobotsTxt.objects.values_list("pk", flat=True)) == [old.pk]
        old.refresh_from_db()
        assert old.is_active

        monkeypatch.setattr(RobotsTxt, "activate", real_activate)
        assert _run("--refresh")[0] == 0
        assert parse_block(RobotsTxt.objects.get(is_active=True).content).tokens == ("GPTBot",)

    def test_overlapping_runs_leave_one_active_version(self, monkeypatch):
        self._outdated()
        real_activate = RobotsTxt.activate
        calls = []

        def overlapping(self, *args, **kwargs):
            if not calls:
                calls.append(1)
                _run("--refresh")  # a second copy runs while the first is publishing
            return real_activate(self, *args, **kwargs)

        monkeypatch.setattr(RobotsTxt, "activate", overlapping)
        assert _run("--refresh")[0] == 0
        assert RobotsTxt.objects.filter(is_active=True).count() == 1
        assert parse_block(RobotsTxt.objects.get(is_active=True).content).tokens == ("GPTBot",)

    def test_lost_race_exits_one(self, monkeypatch):
        from django.db import IntegrityError

        self._outdated()

        def lost(self, *args, **kwargs):
            raise IntegrityError("seo_suite_robots_single_active_per_scope")

        monkeypatch.setattr(RobotsTxt, "activate", lost)
        code, _, err = _run("--refresh")
        assert code == 1 and "same time" in err
        assert RobotsTxt.objects.count() == 1

    def test_broken_data_file_fails(self, monkeypatch):
        def broken():
            raise PresetsDataError("broken")

        monkeypatch.setattr(ai_crawlers, "presets", broken)
        code, _, err = _run("--list")
        assert code == 1 and "broken" in err

    def test_usage_error_exits_one(self):
        import os
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "django", "seo_robots_presets", "--check", "--refresh"],
            capture_output=True,
            text=True,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
            check=False,
        )
        assert result.returncode == 1
        assert "not allowed with" in result.stderr

    def test_bad_site_exits_one(self):
        import os
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "django", "seo_robots_presets", "--check", "--site", "0"],
            capture_output=True,
            text=True,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
            check=False,
        )
        assert result.returncode == 1


# ---------------------------------------------------------------------- system check


def _check_ids():
    return [message.id for message in seo_checks.check_ai_crawler_data()]


class TestCheck:
    def test_fresh_data_is_silent(self, monkeypatch):
        monkeypatch.setattr(ai_crawlers, "_today", lambda: presets().reviewed + datetime.timedelta(days=365))
        assert _check_ids() == []

    def test_stale_data_is_info(self, monkeypatch):
        monkeypatch.setattr(ai_crawlers, "_today", lambda: presets().reviewed + datetime.timedelta(days=366))
        messages = seo_checks.check_ai_crawler_data()
        assert [m.id for m in messages] == ["seo_suite.I030"]
        assert messages[0].level == checks.INFO

    def test_broken_data_is_an_error(self, monkeypatch):
        def broken():
            raise PresetsDataError("broken")

        monkeypatch.setattr(ai_crawlers, "presets", broken)
        assert _check_ids() == ["seo_suite.E033"]

    def test_registered(self):
        assert seo_checks.check_ai_crawler_data in seo_checks.ALL_CHECKS
