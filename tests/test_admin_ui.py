import re
from html.parser import HTMLParser

from zzhuan.admin_ui import ADMIN_HTML


class ConsoleParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.tabs = []
        self.assets = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "id" in values:
            self.ids.append(values["id"])
        if "data-tab" in values:
            self.tabs.append(values["data-tab"])
        if tag in {"script", "img", "link"}:
            self.assets.extend(v for k, v in attrs if k in {"href", "src"})


def test_console_bundle_includes_all_panels_without_external_assets():
    parser = ConsoleParser()
    parser.feed(ADMIN_HTML)
    assert len(parser.ids) == len(set(parser.ids))
    assert not parser.assets
    assert set(parser.tabs) == {"overview", "events", "sources", "rules", "delivery", "gateway", "ops"}
    assert all("tab-" + tab in parser.ids for tab in parser.tabs)
    assert not re.search(r"<!-- (scripts|styles|panels|dialogs) -->", ADMIN_HTML)


def test_admin_console_keeps_session_in_memory_and_excludes_demo():
    assert "localStorage" not in ADMIN_HTML
    assert "sessionStorage" not in ADMIN_HTML
    assert "offline-demo" not in ADMIN_HTML
    assert "fetch(path" in ADMIN_HTML
    assert "api('/v1/admin/health')" in ADMIN_HTML
    assert "api('/v1/admin/overview')" in ADMIN_HTML
