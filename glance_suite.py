import argparse
import base64
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import tempfile
import threading
import time
import traceback
from urllib.parse import urlencode, urlsplit

from probe import prepare_windows_release, request_json, wait_ready
from sync_test import until


ROOT = Path(__file__).resolve().parent
PREF = "zen.folders.owned-tabs-in-folder"
ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
WORD = "ZenContextProbe"


@dataclass(frozen=True)
class Folder:
    tabs: int
    source_index: int | None = None
    collapsed: bool = False
    children: tuple["Folder", ...] = ()


@dataclass(frozen=True)
class Case:
    name: str
    folders: tuple[Folder, ...] = ()
    extra_pins: int = 0


CASES = (
    Case("standalone-pin"),
    Case("two-standalone-pins", extra_pins=1),
    Case("expanded-folder-one-tab", (Folder(1, 0),)),
    Case("expanded-folder-two-tabs", (Folder(2, 0),)),
    Case("collapsed-folder-one-tab", (Folder(1, 0, True),)),
    Case("collapsed-folder-two-tabs", (Folder(2, 0, True),)),
    Case("two-expanded-folders", (Folder(1, 0), Folder(1))),
    Case("two-folders-source-collapsed", (Folder(1, 0, True), Folder(1))),
    Case("four-folders-27-tabs", (Folder(5, collapsed=True), Folder(7, 3, True),
                                  Folder(3, collapsed=True), Folder(12))),
    Case("nested-source-and-other-folders",
         (Folder(2, children=(Folder(2, 1, True, (Folder(2),)), Folder(2))),
          Folder(3, collapsed=True), Folder(4)), extra_pins=1),
)


class GlanceFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path not in ("/source", "/preview", "/search", "/ordinary", "/existing"):
            self.send_error(404)
            return
        body = (ROOT / "glance_fixture.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Browser:
    def __init__(self, session_url):
        self.session_url = session_url

    def command(self, path, payload=None, method=None):
        return request_json(self.session_url + path, payload, method)["value"]

    def context(self, name):
        self.command("/moz/context", {"context": name})

    def script(self, code, *args, asynchronous=False):
        endpoint = "/execute/async" if asynchronous else "/execute/sync"
        return self.command(endpoint, {"script": code, "args": args})

    def element(self, selector):
        return self.command("/element", {"using": "css selector", "value": selector})

    def click(self, selector):
        self.command(f"/element/{self.element(selector)[ELEMENT]}/click", {})

    def actions(self, kind, name, actions):
        source = {"type": kind, "id": name, "actions": actions}
        if kind == "pointer":
            source["parameters"] = {"pointerType": "mouse"}
        self.command("/actions", {"actions": [source]})

    def inventory(self):
        return self.script("""
            const tabs = new Set([...gBrowser.tabs, ...document.querySelectorAll("tab[zen-glance-tab]")]);
            return [...tabs].map(tab => ({
                id: tab.id, url: tab.linkedBrowser?.currentURI?.spec ?? null,
                pinned: tab.pinned, folder: tab.group?.isZenFolder ? tab.group.id : null,
                section: tab.closest(".zen-workspace-pinned-tabs-section, #pinned-tabs-container") ? "pinned"
                    : tab.closest(".zen-workspace-normal-tabs-section") ? "regular" : null,
                placeholder: tab.hasAttribute("zen-empty-tab"),
                glance: tab.hasAttribute("zen-glance-tab"),
                selected: tab.selected, owner: tab.owner?.id ?? null,
            }));
        """)


def initialize(browser, search_origin):
    browser.context("chrome")
    setup = browser.script("""
        const [origin, done] = arguments;
        (async () => {
            await Promise.all([gZenWorkspaces.promiseInitialized, gZenStartup.promiseInitialized]);
            const { SearchService } = ChromeUtils.importESModule(
                "moz-src:///toolkit/components/search/SearchService.sys.mjs");
            const { AddonManager } = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
            const engine = await SearchService.addUserEngine({
                name: "Zen Local Fixture", url: origin + "/search?q={searchTerms}",
            });
            await SearchService.setDefault(engine, SearchService.CHANGE_REASON.USER);
            const extensions = await AddonManager.getAddonsByTypes(["extension"]);
            return {
                version: Services.appinfo.version, buildId: Services.appinfo.appBuildID,
                os: Services.appinfo.OS, abi: Services.appinfo.XPCOMABI,
                engine: (await SearchService.getDefault()).name,
                extensions: extensions.filter(addon => addon.isActive &&
                    addon.scope === AddonManager.SCOPE_PROFILE && !addon.isSystem).length,
                ownedTabs: Services.prefs.getBoolPref("zen.folders.owned-tabs-in-folder"),
                contextSearchGlance: Services.prefs.getBoolPref("zen.glance.enable-contextmenu-search"),
                backgroundSearch: Services.prefs.getBoolPref("browser.search.context.loadInBackground"),
            };
        })().then(done, error => done({error: String(error)}));
    """, search_origin, asynchronous=True)
    if (setup.get("engine") != "Zen Local Fixture" or setup.get("ownedTabs") is not False
            or setup.get("extensions") != 0):
        raise RuntimeError(f"Unexpected search or profile setup: {setup}")
    return setup


def arrange_folders(browser, case):
    layout = browser.script("""
        const [spec, extraPins] = arguments;
        const source = gBrowser.selectedTab;
        const makeTab = () => gBrowser.addTrustedTab("about:blank", {inBackground: true, skipAnimation: true});
        gBrowser.pinTab(source);
        const folders = [];
        function create(spec, parent) {
            const ownsSource = spec.source_index !== null;
            const tabs = Array.from({length: spec.tabs - Number(ownsSource)}, makeTab);
            if (ownsSource) tabs.splice(spec.source_index, 0, source);
            const insertBefore = parent?.tabs.find(tab => tab.group === parent);
            const folder = gZenFolders.createFolder(tabs, {
                label: "Fixture folder " + (folders.length + 1), insertBefore,
            });
            folders.push({folder, spec, parent});
            for (const child of spec.children) create(child, folder);
        }
        for (const folder of spec) create(folder, null);
        for (let i = 0; i < extraPins; i++) gBrowser.pinTab(makeTab());
        for (const {folder, spec} of folders) folder.collapsed = spec.collapsed;
        return {
            source: source.id, sourceFolder: source.group?.id ?? null,
            selected: gBrowser.selectedTab === source,
            folders: folders.map(({folder, parent, spec}) => ({
                id: folder.id, parent: folder.group?.id ?? null,
                expectedParent: parent?.id ?? null, collapsed: folder.collapsed,
                expectedCollapsed: spec.collapsed, expectedTabs: spec.tabs,
                tabs: folder.tabs.filter(tab => tab.group === folder && !tab.hasAttribute("zen-empty-tab")).length,
            })),
        };
    """, [asdict(folder) for folder in case.folders], case.extra_pins)
    if not layout["selected"] or any(
        row["parent"] != row["expectedParent"] or row["collapsed"] != row["expectedCollapsed"]
        or row["tabs"] != row["expectedTabs"] for row in layout["folders"]
    ):
        raise RuntimeError(f"Folder layout did not settle as requested: {layout}")
    return layout


def inspect_open_events(browser):
    browser.script("""
        window.zenCanaryOpens = [];
        window.addEventListener("TabOpen", event => {
            const tab = event.target;
            window.zenCanaryOpens.push({
                folder: tab.group?.isZenFolder ? tab.group.id : null, pinned: tab.pinned,
                pinnedSection: !!tab.closest(".zen-workspace-pinned-tabs-section, #pinned-tabs-container"),
            });
        }, true);
    """)


def open_preview(browser, preview_url, source_id):
    browser.context("content")
    browser.click("#open-preview")
    if not browser.script("return sessionStorage.getItem('trustedPreviewClick') === 'true';"):
        raise RuntimeError("The fixture did not receive a trusted link click")
    browser.context("chrome")
    return until(lambda: browser.script("""
        const { NavigableManager } = ChromeUtils.importESModule(
            "chrome://remote/content/shared/NavigableManager.sys.mjs");
        const tab = gBrowser.selectedTab;
        if (!tab.hasAttribute("zen-glance-tab") || gZenGlanceManager.animatingOpen ||
            tab.linkedBrowser?.currentURI?.spec !== arguments[0]) return null;
        const parent = tab.parentElement?.closest("tab");
        if (parent?.id !== arguments[1] && tab.owner?.id !== arguments[1]) return null;
        return {id: tab.id, handle: NavigableManager.getIdForBrowser(tab.linkedBrowser),
                parent: parent?.id ?? null, owner: tab.owner?.id ?? null};
    """, preview_url, source_id), "The linked page did not open as Glance from the source tab", timeout=10)


def search_preview(browser, preview, source_folder):
    browser.context("content")
    browser.command("/window", {"handle": preview["handle"]})
    element = browser.element("#search-word")

    def mouse(button, clicks):
        actions = [{"type": "pointerMove", "x": 0, "y": 0, "origin": element}]
        actions.extend({"type": action, "button": button}
                       for _ in range(clicks) for action in ("pointerDown", "pointerUp"))
        browser.actions("pointer", "mouse", actions)

    mouse(0, 2)
    if browser.script("return window.getSelection().toString();") != WORD:
        raise RuntimeError("Double-click did not select the word in the Glance fixture")
    mouse(2, 1)
    browser.context("chrome")
    menu = until(lambda: browser.script("""
        const popup = document.getElementById("contentAreaContextMenu");
        const item = document.getElementById("context-searchselect");
        if (popup?.state !== "open" || !item || item.hidden || item.searchTerms !== arguments[0]) return null;
        return {label: item.label, engine: item.engine?.name, selectedTab: gBrowser.selectedTab.id,
                sourceCollapsed: document.getElementById(arguments[1])?.collapsed ?? null};
    """, WORD, source_folder), "The browser context menu did not expose Search for the selected word", timeout=8)
    if menu["engine"] != "Zen Local Fixture" or menu["selectedTab"] != preview["id"]:
        raise RuntimeError(f"Search menu had the wrong engine or source: {menu}")
    browser.script("""
        document.getElementById("contentAreaContextMenu").activateItem(
            document.getElementById("context-searchselect"));
    """)
    return menu


def new_tab_at(browser, url, existing):
    previous = None
    changed = 0

    def settled():
        nonlocal previous, changed
        tabs = [tab for tab in browser.inventory() if tab["id"] not in existing and tab["url"] == url]
        if tabs != previous:
            changed = time.monotonic()
            previous = tabs
        if tabs and time.monotonic() - changed >= 0.6:
            if len(tabs) > 1:
                raise RuntimeError(f"More than one new tab opened at {url}: {tabs}")
            if not tabs[0]["glance"] and tabs[0]["section"] is not None:
                return tabs[0]

    return until(settled, f"No new tab settled at {url}", timeout=12)


def ordinary_tab(browser, selected_id, url, os_name):
    browser.script("gBrowser.selectedTab = [...gBrowser.tabs].find(tab => tab.id === arguments[0]);", selected_id)
    if not browser.script("return gBrowser.selectedTab.id === arguments[0] && !gBrowser.selectedTab.hasAttribute('zen-glance-tab');", selected_id):
        raise RuntimeError("Could not select a full tab before the new-tab shortcut")
    existing = {tab["id"] for tab in browser.inventory()}
    modifier = "\ue03d" if os_name == "Darwin" else "\ue009"
    browser.actions("key", "keyboard", [
        {"type": "keyDown", "value": modifier}, {"type": "keyDown", "value": "t"},
        {"type": "keyUp", "value": "t"}, {"type": "keyUp", "value": modifier},
    ])
    until(lambda: browser.script("return gURLBar.focused || gBrowser.selectedTab.id !== arguments[0];", selected_id),
          "New-tab shortcut did not focus the address field", timeout=6)
    browser.actions("key", "keyboard", [
        {"type": action, "value": key} for key in url + "\ue007" for action in ("keyDown", "keyUp")
    ])
    return new_tab_at(browser, url, existing)


def misplaced(tab):
    return tab["pinned"] or tab["folder"] is not None or tab["section"] == "pinned"


def capture_window(browser, evidence, report, phase):
    filename = f"{report['name']}-{phase}-window.png"
    try:
        browser.context("chrome")
        result = browser.script("""
            const done = arguments[0];
            (async () => {
                const rect = new DOMRect(0, 0, window.innerWidth, window.innerHeight);
                const bitmap = await window.browsingContext.currentWindowGlobal.drawSnapshot(rect, 1, "white");
                try {
                    const canvas = document.createElementNS("http://www.w3.org/1999/xhtml", "canvas");
                    canvas.width = rect.width;
                    canvas.height = rect.height;
                    canvas.getContext("2d").drawImage(bitmap, 0, 0);
                    return {png: canvas.toDataURL("image/png").split(",")[1]};
                } finally {
                    bitmap.close();
                }
            })().then(done, error => done({error: String(error)}));
        """, asynchronous=True)
        if not result.get("png"):
            raise RuntimeError(result.get("error", "Browser snapshot returned no image"))
        (evidence / filename).write_bytes(base64.b64decode(result["png"], validate=True))
        report.setdefault("screenshots", {})[phase] = filename
    except Exception as error:
        report.setdefault("screenshotErrors", {})[phase] = str(error)


def run_case(browser, case, origin, report, evidence):
    preview = origin.replace("127.0.0.1", "localhost") + "/preview"
    search_origin = origin.replace("127.0.0.1", "search.zen.test")
    report["browser"] = initialize(browser, search_origin)
    browser.context("content")
    browser.command("/url", {"url": origin + "/source?" + urlencode({"preview": preview})})
    browser.context("chrome")
    layout = report["layout"] = arrange_folders(browser, case)
    report["before"] = browser.inventory()
    if any(misplaced(tab) and not tab["pinned"] and not tab["placeholder"] for tab in report["before"]):
        raise RuntimeError("The fixture started with an unpinned tab in the pinned section")
    source = next(tab for tab in report["before"] if tab["id"] == layout["source"])
    if not source["pinned"] or source["section"] != "pinned" or source["folder"] != layout["sourceFolder"]:
        raise RuntimeError(f"The fixture source was not pinned in its requested location: {source}")
    browser.script('Services.prefs.setBoolPref("zen.urlbar.replace-newtab", true);')
    inspect_open_events(browser)
    report["preview"] = open_preview(browser, preview, source["id"])
    existing = {tab["id"] for tab in browser.inventory()}
    report["menu"] = search_preview(browser, report["preview"], layout["sourceFolder"])
    result = new_tab_at(browser, search_origin + "/search?" + urlencode({"q": WORD}), existing)
    report["search"] = result
    if misplaced(result):
        report["failures"].append("Search result landed in the pinned section, was pinned, or entered a folder.")

    comparison = case.name in {"expanded-folder-one-tab", "collapsed-folder-one-tab"}
    if comparison or report["failures"]:
        capture_window(browser, evidence, report, "after-search")

    report["ordinary"] = ordinary_tab(browser, result["id"], origin + "/ordinary", report["browser"]["os"])
    if misplaced(report["ordinary"]):
        report["failures"].append("New-tab shortcut created a tab in the pinned section or a folder.")
    if comparison or report["failures"]:
        capture_window(browser, evidence, report, "after-new-tab")
    report["after"] = browser.inventory()
    source_after = next(tab for tab in report["after"] if tab["id"] == source["id"])
    if (source_after["pinned"], source_after["folder"], source_after["section"]) != (
        source["pinned"], source["folder"], source["section"]
    ):
        report["failures"].append("The source pin or folder membership changed.")


def run_session(base, binary, profile, case, origin, evidence):
    report = {"name": case.name, "failures": []}
    browser = None
    try:
        profile.mkdir()
        session = request_json(base + "/session", {"capabilities": {"alwaysMatch": {
            "browserName": "firefox", "moz:firefoxOptions": {
                "binary": str(binary), "args": ["-headless", "-no-remote", "-profile", str(profile)],
                "prefs": {PREF: False, "zen.welcome-screen.seen": True,
                          "zen.urlbar.replace-newtab": False, "network.dns.localDomains": "search.zen.test",
                          "browser.shell.checkDefaultBrowser": False, "app.update.auto": False},
            },
        }}})["value"]
        browser = Browser(base + "/session/" + session["sessionId"])
        run_case(browser, case, origin, report, evidence)
    except Exception:
        report["error"] = traceback.format_exc()
    finally:
        if browser:
            try:
                browser.context("chrome")
                report["tabOpens"] = browser.script("return window.zenCanaryOpens ?? [];")
                if "error" in report or report["failures"]:
                    report["lastInventory"] = browser.inventory()
                    if "error" in report:
                        capture_window(browser, evidence, report, "diagnostic")
            except Exception as error:
                report["diagnosticError"] = str(error)
            try:
                browser.command("", method="DELETE")
            except Exception as error:
                report.setdefault("error", f"WebDriver session cleanup failed: {error}")
    report["verdict"] = "FAIL" if report["failures"] else "UNVERIFIED" if "error" in report else "PASS"
    (evidence / f"{case.name}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def run_cases(binary, driver, root, evidence, cases):
    with ThreadingHTTPServer(("127.0.0.1", 0), GlanceFixture) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.socket() as port_socket:
                port_socket.bind(("127.0.0.1", 0))
                port = port_socket.getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            origin = f"http://127.0.0.1:{server.server_port}"
            print(f"Fixture: {origin} | GeckoDriver: {base}", flush=True)
            env = {key: value for key, value in os.environ.items() if key != "GITHUB_TOKEN"}
            with (evidence / "geckodriver.log").open("w") as log, subprocess.Popen(
                [str(driver), "--host", "127.0.0.1", "--port", str(port), "--allow-system-access", "--log", "debug"],
                stdout=log, stderr=subprocess.STDOUT, env=env,
            ) as process:
                try:
                    wait_ready(base + "/status", process)
                    for case in cases:
                        result = run_session(base, binary, root / case.name, case, origin, evidence)
                        print(f"{case.name}: {result['verdict']}", flush=True)
                        yield result
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
        finally:
            server.shutdown()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description="Test Zen's Glance search and sidebar placement")
    parser.add_argument("--binary", type=Path, help="Use this installed Zen binary")
    parser.add_argument("--driver", type=Path, help="Use this installed GeckoDriver with --binary")
    parser.add_argument("--evidence", type=Path, default=Path("evidence/glance"))
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES])
    args = parser.parse_args()
    if bool(args.binary) != bool(args.driver):
        parser.error("--binary and --driver must be used together")
    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    report = {"platform": platform.platform(), "suite_revision": os.getenv("GITHUB_SHA", "local"), "cases": []}
    started = time.monotonic()
    cases = [case for case in CASES if not args.case or case.name in args.case]
    try:
        with tempfile.TemporaryDirectory(prefix="zen-glance-") as temporary:
            root = Path(temporary)
            if args.binary:
                binary, driver = args.binary.resolve(strict=True), args.driver.resolve(strict=True)
            elif platform.system() == "Windows":
                binary, driver = prepare_windows_release(root, evidence, report, lambda stage: print(stage, flush=True))
            else:
                raise RuntimeError("Specify --binary and --driver for a local run outside Windows")
            report["cases"].extend(run_cases(binary, driver, root, evidence, cases))
    except Exception:
        report["error"] = traceback.format_exc()
        print(report["error"], flush=True)

    counts = {status: sum(case["verdict"] == status for case in report["cases"])
              for status in ("PASS", "FAIL", "UNVERIFIED")}
    report["classification"] = (
        "FAIL" if counts["FAIL"] else "UNVERIFIED" if "error" in report or counts["PASS"] != len(cases) else "PASS"
    )
    report["seconds"] = round(time.monotonic() - started, 1)
    (evidence / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [f"## Glance sidebar placement — {report['classification']}", "",
             f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['UNVERIFIED']} unverified in {report['seconds']} seconds.", "",
             "| Case | Verdict | Search section | Follow-up section |", "| --- | --- | --- | --- |"]
    for case in report["cases"]:
        lines.append(f"| {case['name']} | {case['verdict']} | {case.get('search', {}).get('section') or '—'} | "
                     f"{case.get('ordinary', {}).get('section') or '—'} |")
    summary = "\n".join(lines) + "\n"
    (evidence / "summary.md").write_text(summary, encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(summary)
    print(summary)
    return {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}[report["classification"]]


if __name__ == "__main__":
    raise SystemExit(main())
