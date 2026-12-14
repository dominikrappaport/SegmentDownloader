"""Starting Firefox and the JavaScript the downloader runs in Strava's pages.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

from selenium import webdriver
from selenium.webdriver.firefox.options import Options as FirefoxOptions


def create_firefox(headless: bool = False) -> webdriver.Firefox:
    """Start Firefox with a fresh profile.

    :param headless: Run Firefox without a visible window
    :exception WebDriverException: If Firefox can't be started"""
    options = FirefoxOptions()
    if headless:
        options.add_argument("-headless")
    return webdriver.Firefox(options=options)


# JavaScript fetching a URL with the browser's session (cookies). Returns the HTTP
# status, the body, the final URL (after redirects) and the headers needed to
# recognise a block. Used with execute_async_script: the last argument is the
# callback. Status 0 means the request failed (e.g. no network).
FETCH_SCRIPT = """
const url = arguments[0];
const done = arguments[arguments.length - 1];
fetch(url, {credentials: "same-origin", headers: {"Accept": "application/json"}})
    .then((response) => response.text().then((body) => done({
        status: response.status,
        body,
        url: response.url,
        contentType: response.headers.get("content-type") || "",
        retryAfter: response.headers.get("retry-after"),
    })))
    .catch((error) => done({status: 0, body: String(error), url, contentType: "", retryAfter: null}));
"""

# JavaScript returning the page data Next.js embedded in the segment page, or null
PAGE_PROPS_SCRIPT = """
const element = document.getElementById("__NEXT_DATA__");
if (!element) {
    return null;
}
try {
    return JSON.stringify(JSON.parse(element.textContent).props.pageProps);
} catch (error) {
    return null;
}
"""

# JavaScript summarising the page structure for debugging. It lists tables,
# elements that look like parts of a leaderboard, buttons, links that look like
# pagination and frames, but no athlete names (links to athlete profiles are
# left out and table rows are only counted).
DEBUG_SUMMARY_SCRIPT = """
const describe = (el) => {
    const parts = [el.tagName.toLowerCase()];
    if (el.id) parts.push("#" + el.id);
    const cls = typeof el.className === "string" ? el.className.trim() : "";
    if (cls) parts.push("." + cls.split(/\\s+/).join("."));
    for (const attr of ["data-testid", "data-cy", "role", "aria-label"]) {
        const value = el.getAttribute(attr);
        if (value) parts.push(`[${attr}="${value}"]`);
    }
    return parts.join("");
};
const path = (el) => {
    const chain = [];
    for (let e = el; e && e !== document.body; e = e.parentElement) {
        chain.unshift(describe(e));
    }
    return chain.join(" > ");
};
const short = (text) => (text || "").trim().replace(/\\s+/g, " ").slice(0, 60);
const lines = [];
lines.push("URL: " + location.href);
lines.push("Title: " + document.title);
lines.push("");
const tables = document.querySelectorAll("table");
lines.push(`== Tables (${tables.length}) ==`);
tables.forEach((t) => {
    lines.push(path(t));
    const heads = Array.from(t.querySelectorAll("thead th, thead td"), (c) => short(c.innerText));
    lines.push("  header: " + JSON.stringify(heads));
    lines.push("  body rows: " + t.querySelectorAll("tbody tr").length);
});
lines.push("");
const pattern = /leaderboard|result|pagination|paging|filter|effort|rank/i;
const matches = Array.from(document.querySelectorAll("body *")).filter((el) =>
    pattern.test([el.id, typeof el.className === "string" ? el.className : "",
        el.getAttribute("data-testid") || "", el.getAttribute("data-cy") || ""].join(" "))
);
lines.push(`== Elements with leaderboard/result/pagination/filter/effort/rank in id, class or test id (${matches.length}, max. 200) ==`);
matches.slice(0, 200).forEach((el) => lines.push(path(el) + `  (${el.children.length} children)`));
lines.push("");
const buttons = document.querySelectorAll("button, [role=button], select, summary");
lines.push(`== Buttons and selects (${buttons.length}, max. 150) ==`);
Array.from(buttons).slice(0, 150).forEach((el) =>
    lines.push(describe(el) + "  text: " + JSON.stringify(short(el.innerText || el.value)))
);
lines.push("");
const links = Array.from(document.querySelectorAll("a")).filter((a) =>
    !/\\/athletes\\//.test(a.getAttribute("href") || "") &&
    (/page=|filter=|age_group|weight_class|gender/.test(a.getAttribute("href") || "") ||
     /^[\\u2190\\u2192<>\\d]+$|next|prev/i.test(short(a.innerText))));
lines.push(`== Pagination/filter-like links (${links.length}, max. 100) ==`);
links.slice(0, 100).forEach((a) =>
    lines.push(describe(a) + "  text: " + JSON.stringify(short(a.innerText)) + "  href: " + a.getAttribute("href"))
);
lines.push("");
const frames = document.querySelectorAll("iframe");
lines.push(`== Frames (${frames.length}) ==`);
frames.forEach((f) => lines.push(describe(f) + "  src: " + f.getAttribute("src")));
return lines.join("\\n");
"""
