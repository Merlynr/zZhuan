"""Bundle the self-contained admin page without a build step or external requests."""

from pathlib import Path


def _asset(name: str) -> str:
    return (Path(__file__).parent / "console" / name).read_text(encoding="utf-8")


ADMIN_HTML = (
    _asset("index.html")
    .replace("<!-- styles -->", _asset("base.css") + _asset("dashboard.css"))
    .replace("<!-- panels -->", _asset("panels.html"))
    .replace("<!-- dialogs -->", _asset("dialogs.html"))
    .replace(
        "<!-- scripts -->",
        "\n".join(_asset(name) for name in (
            "console.js", "icons.js", "globe.js", "topology.js", "dashboard.js", "trends.js", "session.js"
        )),
    )
)
