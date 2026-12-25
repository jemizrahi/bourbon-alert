// Relay for the app's shared feed (Our Bar check-offs, trivia answers, shot-paid marks).
// ntfy.sh refuses posts sent straight from the web page (403 "blocked"), so the page talks to this
// function and the function talks to ntfy. GET = the last 24 hours of messages; POST = add one.
const TOPIC = "joe-bourbon-trivia-hvk1gc3e";
const NTFY = `https://ntfy.sh/${TOPIC}`;
const HEAD = { "Cache-Control": "no-store" };

function allowed(m) {
  if (!m || typeof m !== "object") return false;
  if (m.type === "bar") return ["joe", "james", "will"].includes(m.who) && typeof m.bottle === "string" && m.bottle.length <= 80;
  if (m.type === "paid" || m.type === "unpaid") return typeof m.month === "string" && typeof m.debtor === "string";
  return typeof m.name === "string" && m.name.length <= 24 && typeof m.day === "string";   // trivia answer
}

exports.handler = async (event) => {
  try {
    if (event.httpMethod === "GET") {
      const r = await fetch(`${NTFY}/json?poll=1&since=24h`, { headers: { "User-Agent": "bourbon-drops-app" } });
      return { statusCode: r.ok ? 200 : 502, headers: { ...HEAD, "Content-Type": "application/x-ndjson" }, body: r.ok ? await r.text() : "" };
    }
    if (event.httpMethod === "POST") {
      const body = String(event.body || "");
      let m; try { m = JSON.parse(body); } catch (e) { return { statusCode: 400, headers: HEAD, body: "bad json" }; }
      if (body.length > 600 || !allowed(m)) return { statusCode: 400, headers: HEAD, body: "not allowed" };
      const r = await fetch(NTFY, { method: "POST", body: JSON.stringify(m), headers: { "User-Agent": "bourbon-drops-app" } });
      return { statusCode: r.ok ? 200 : 502, headers: HEAD, body: r.ok ? "ok" : `ntfy ${r.status}` };
    }
    return { statusCode: 405, headers: HEAD, body: "" };
  } catch (e) {
    return { statusCode: 502, headers: HEAD, body: "relay failed" };
  }
};
