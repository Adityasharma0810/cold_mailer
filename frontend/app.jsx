import React, {
  useState as state,
  useEffect as effect,
  useRef as ref,
} from "react";
import { createRoot } from "react-dom/client";
import {
  Send,
  Sun,
  Moon,
  Search,
  Sparkles,
  CircleAlert,
  CircleCheck,
  Inbox,
  Bell,
  Users,
  LayoutDashboard,
  Layers,
  ClipboardCheck,
  Settings,
  Mic,
  AudioLines,
  Activity,
  KeyRound,
  ChartColumn,
  ShieldCheck,
  UserRound,
  Bot,
  PanelRightOpen,
  ArrowRight,
  RefreshCw,
  Square,
  Lock,
  Check,
  Plus,
  ChevronRight,
  X,
  Power,
  Volume2,
  VolumeX,
  Play,
  Minus,
  PanelRight,
  Maximize2,
  Minimize2,
} from "lucide-react";
import { MessageReader, displayDate } from "./mail";
import { startOrb } from "./orb";
import replyClip from "./reply.wav";
import repliesClip from "./replies.wav";
import "./style.css";
import { Flight, Overview, ActivityChart, Checklist, Jump } from "./flight";
const pages = {
  Dashboard: LayoutDashboard,
  Inbox: Inbox,
  "Approval queue": ClipboardCheck,
  Alerts: Bell,
  Leads: Users,
  Campaigns: Layers,
  Analytics: ChartColumn,
  Assistant: Bot,
  Persona: UserRound,
  Accounts: KeyRound,
  "Models & voice": AudioLines,
  Deliverability: ShieldCheck,
  Settings,
  Logs: Activity,
};
const widget = location.search === "?widget",
  desktop = window.desktop,
  control = (a, b) => desktop?.control(a, b);
let refresh, toast;
const title = (s) =>
  s.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());
async function api(path, data, method = data === undefined ? "GET" : "POST") {
  const file = data instanceof FormData;
  const r = await fetch("/api/" + path, {
    method,
    headers: file ? {} : { "Content-Type": "application/json" },
    body: file ? data : JSON.stringify(data),
  });
  if (r.headers.get("content-type")?.startsWith("audio")) return r.blob();
  const v = await r.json();
  if (!r.ok)
    throw Error(
      typeof v.detail === "string" ? v.detail : JSON.stringify(v.detail || v),
    );
  return v;
}
async function act(path, body = {}, method, done) {
  method = method || "POST";
  try {
    let v = await api(path, body, method);
    refresh();
    if (done) done(v);
    else toast("Saved");
    return v;
  } catch (e) {
    toast(e.message, true);
  }
}
const del = (path) =>
  confirm("Permanently remove this item?") && act(path, {}, "DELETE");
function use(path, ms = 0) {
  const [data, set] = state(null);
  effect(() => {
    let live = true;
    set(null);
    async function load() {
      try {
        const v = await api(path);
        if (live) set(v);
      } catch (e) {
        if (live) toast(e.message, true);
      }
    }
    load();
    window.addEventListener("refresh", load);
    const t = ms && setInterval(load, ms);
    return () => {
      live = false;
      clearInterval(t);
      window.removeEventListener("refresh", load);
    };
  }, [path, ms]);
  return data;
}
function Form({
  path,
  fields,
  values = {},
  submit = "Save",
  method,
  done,
  transform = (x) => x,
  ask,
}) {
  const [busy, set] = state(false);
  return (
    <form
      onSubmit={async (e) => {
        e.preventDefault();
        if (busy || (ask && !confirm(ask))) return;
        const form = e.currentTarget;
        const out = {};
        for (const el of form.elements)
          if (el.name)
            out[el.name] =
              el.type === "checkbox"
                ? el.checked
                : el.type === "number"
                  ? Number(el.value)
                  : el.value;
        set(true);
        const ok = await act(path, transform(out), method, done);
        if (ok && !Object.keys(values).length) form.reset();
        set(false);
      }}
    >
      {Object.entries(fields).map(([k, type]) => (
        <label key={k} className={type === "area" ? "wide" : ""}>
          {title(k)}
          {Array.isArray(type) ? (
            <select name={k} defaultValue={values[k]}>
              {type.map((o) => (
                <option key={o.id || o} value={o.id ?? o}>
                  {o.name ?? o.label ?? o.id ?? o}
                </option>
              ))}
            </select>
          ) : type === "area" ? (
            <textarea name={k} defaultValue={values[k]} />
          ) : type === "check" ? (
            <input name={k} type="checkbox" defaultChecked={!!values[k]} />
          ) : (
            <input
              type={type || "text"}
              name={k}
              step="any"
              defaultValue={values[k]}
              autoComplete="off"
            />
          )}
        </label>
      ))}
      <button className="primary" disabled={busy}>
        {busy ? "Working…" : submit}
      </button>
    </form>
  );
}
function Box({ name, children, action }) {
  return (
    <section>
      {name && (
        <div className="row">
          <h3>{name}</h3>
          {action}
        </div>
      )}
      {children}
    </section>
  );
}
function List({ items, empty = "Nothing here yet", children }) {
  return !items ? (
    <p className="loading" role="status">
      Loading…
    </p>
  ) : items.length ? (
    items.map((a, i) => (
      <div className="item" key={a.id || i}>
        {children(a)}
      </div>
    ))
  ) : (
    <p className="empty">
      <Inbox />
      {empty}
    </p>
  );
}
function Info({ value }) {
  return value ? (
    <details>
      <summary>Details</summary>
      <pre>{JSON.stringify(value, null, 2)}</pre>
    </details>
  ) : null;
}
function Quota({ data }) {
  return Object.entries(data?.providers || {}).map(([key, p]) => (
    <div key={key} className="quota">
      <b>{title(key)}</b>
      {p.configured ? (
        Object.entries(p.total).map(([k, v]) => (
          <span key={k}>
            {k.toUpperCase()} {v.used}/{v.limit}
            <progress value={v.used} max={v.limit || 1} />
          </span>
        ))
      ) : (
        <small>No keys added</small>
      )}
    </div>
  ));
}
function Campaign({ c }) {
  let path = "campaigns/" + c.id + "/",
    active = c.status === "active";
  return (
    <div className="row">
      <b>{c.name}</b>
      <em>{c.status}</em>
      <button
        onClick={() => {
          if (
            active ||
            confirm("Activate this campaign and its scheduled jobs?")
          )
            act(
              path +
                (active ? "pause" : c.status === "paused" ? "resume" : "start"),
            );
        }}
      >
        {active ? "Pause" : "Start"}
      </button>
    </div>
  );
}
function Alert({ a, go }) {
  return (
    <>
      <button
        className="link"
        onClick={() => {
          if (!widget) act("alerts/" + a.id + "/read");
          go("Inbox", a.thread_id);
        }}
      >
        {a.title} <ArrowRight />
      </button>
      <p>{a.summary || a.body}</p>
      <b>{a.next_action}</b>
    </>
  );
}
function Conversation({ t, go, preview = false }) {
  const sender =
    t.latest_from
      ?.replace(/\s*<[^<>]*>\s*$/, "")
      .replace(/^"|"$/g, "")
      .trim() ||
    t.latest_from?.replace(/[<>]/g, "").trim() ||
    t.contact_name ||
    t.company ||
    t.contact_email ||
    "Unknown sender";
  const initials = sender
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((w) => w[0])
    .join("")
    .toUpperCase();
  return (
    <button className="conversation" onClick={() => go("Inbox", t.id)}>
      <span
        className={
          "avatar " +
          ["gold", "mint", "purple", "blue"][sender.charCodeAt(0) % 4]
        }
      >
        {initials}
      </span>
      <span>
        <b>
          {!!t.unread && <i />}
          {sender}
        </b>
        <span>{t.subject || "(No subject)"}</span>
        {preview && (
          <small>
            {(t.latest_snippet || t.summary || "")
              .replace(/https?:\/\/[^\s<>]{45,}/gi, "[link]")
              .replace(/<[^>]+>/g, " ")
              .replace(/\s+/g, " ")}
          </small>
        )}
      </span>
      {preview && <time>{displayDate(t.last_message_at, true)}</time>}
      {preview && t.category && (
        <em>
          {t.category} {t.importance}
        </em>
      )}
      <ChevronRight />
    </button>
  );
}
function Dashboard({ d, go }) {
  const profile = use("personas")?.personas.find((p) => p.is_default);
  const name = profile?.full_name?.trim().split(/\s+/)[0];
  return (
    <>
      <Overview d={d} go={go} name={name} />
      <div className="home-columns">
        <ActivityChart d={d} />
        <Checklist d={d} go={go} />
        <div>
          <Box
            name="Recent conversations"
            action={
              <button className="link" onClick={() => go("Inbox")}>
                Inbox <ArrowRight />
              </button>
            }
          >
            <List
              items={d.recent_threads}
              empty={
                d.accounts.length
                  ? "No conversations yet."
                  : "Connect an account to watch for replies."
              }
            >
              {(t) => <Conversation t={t} go={go} />}
            </List>
          </Box>
          <Box
            name="Campaigns"
            action={
              <button onClick={() => go("Campaigns")}>
                <Plus />
                New
              </button>
            }
          >
            <List
              items={d.campaigns}
              empty="Create a campaign to organize your outreach."
            >
              {(c) => <Campaign c={c} />}
            </List>
          </Box>
        </div>
        <div>
          <Box
            name="Priority alerts"
            action={
              <button className="link" onClick={() => go("Alerts")}>
                All alerts <ArrowRight />
              </button>
            }
          >
            <List
              items={d.recent_alerts.slice(0, 3)}
              empty="No important mail yet."
            >
              {(a) => <Alert a={a} go={go} />}
            </List>
          </Box>
          <Box name="Writing quota">
            <Quota data={d.quota} />
          </Box>
        </div>
      </div>
    </>
  );
}
function Mail({ id, go }) {
  const [query, search] = state(""),
    [filter, setFilter] = state(""),
    [unread, onlyUnread] = state(false),
    [offset, page] = state(0);
  const limit = 50;
  effect(() => {
    const timer = setTimeout(() => {
      setFilter(query.trim());
      page(0);
    }, 250);
    return () => clearTimeout(timer);
  }, [query]);
  const data = use(
    "inbox/threads?" +
      new URLSearchParams({ q: filter, limit, offset, unread }),
    15000,
  );
  effect(() => {
    if (data && offset && offset >= data.total)
      page(Math.max(0, offset - limit));
  }, [data, offset]);
  function move(next) {
    page(next);
    window.scrollTo(0, 0);
  }
  if (id) return <Thread key={id} id={id} go={go} />;
  const pages = data && data.total > limit && (
    <div className="pagination">
      <small>
        {offset + 1}–{offset + data.threads.length} of {data.total}
      </small>
      <button disabled={!offset} onClick={() => move(offset - limit)}>
        Previous
      </button>
      <button
        disabled={offset + limit >= data.total}
        onClick={() => move(offset + limit)}
      >
        Next
      </button>
    </div>
  );
  return (
    <Box
      name="Conversations"
      action={
        <button
          onClick={() =>
            act("inbox/check", {}, null, (v) =>
              toast(JSON.stringify(v.results)),
            )
          }
        >
          <RefreshCw />
          Check mail
        </button>
      }
    >
      <div className="actions">
        <input
          type="search"
          aria-label="Search all conversations"
          placeholder="Search sender, subject or message"
          value={query}
          onChange={(e) => search(e.target.value)}
        />
        <div className="segments">
          {["All", "Unread"].map((label, i) => (
            <button
              key={label}
              aria-pressed={!!i === unread}
              onClick={() => {
                onlyUnread(!!i);
                page(0);
              }}
            >
              {label}
            </button>
          ))}
        </div>
        {pages}
      </div>
      <List
        empty={
          filter
            ? "No matching conversations."
            : unread
              ? "No unread conversations."
              : "No conversations yet."
        }
        items={data?.threads}
      >
        {(t) => <Conversation t={t} go={go} preview />}
      </List>
      {pages}
    </Box>
  );
}
function Thread({ id, go }) {
  const path = "inbox/threads/" + id,
    d = use(path);
  return (
    <>
      <button className="back-mail" onClick={() => go("Inbox")}>
        ← All conversations
      </button>
      <Box
        name={d?.thread.subject || "(No subject)"}
        action={<button onClick={() => act(path + "/read")}>Mark read</button>}
      >
        <List
          items={d?.messages.slice().reverse()}
          empty="There are no saved messages in this conversation."
        >
          {(m) => (
            <MessageReader message={m} latest={m.id === d.messages.at(-1)?.id}>
              {m.direction === "in" && (
                <details>
                  <summary>Fix this label</summary>
                  <Form
                    path={"inbox/messages/" + m.id + "/label"}
                    values={d.thread}
                    fields={{ category: d.categories, importance: "number" }}
                  />
                </details>
              )}
            </MessageReader>
          )}
        </List>
      </Box>
      <Box name="Reply">
        <Form
          path={path + "/draft-reply"}
          fields={{ instruction: "area" }}
          submit="Draft reply"
          done={() => go("Approval queue")}
        />
      </Box>
    </>
  );
}
function Draft({ d: summary }) {
  const d = use("drafts/" + summary.id)?.draft;
  const [dirty, mark] = state(false);
  if (!d) return null;
  const path = "drafts/" + d.id;
  return (
    <Box
      name={d.contact_email || d.subject}
      action={
        <em>
          {d.status} · {d.variant}
        </em>
      }
    >
      {d.status === "approved" ? (
        <>
          <h3>{d.subject}</h3>
          <p style={{ whiteSpace: "pre-wrap" }}>{d.body}</p>
          <p>
            {d.approved_by === "auto" ? "Automatically approved" : "Approved"} ·{" "}
            {d.include_files ? "Persona files included" : "No attachments"}
          </p>
          {d.scheduled_at && (
            <p>
              Eligible for delivery from{" "}
              {new Date(d.scheduled_at).toLocaleString()}
            </p>
          )}
        </>
      ) : (
        <div onChange={() => mark(true)}>
          <Form
            key={JSON.stringify([d.body, d.subject, d.include_files])}
            path={path}
            method="PUT"
            fields={{ subject: "", body: "area", include_files: "check" }}
            values={d}
            submit={
              d.status === "rejected"
                ? "Recheck and return to review"
                : "Save & check"
            }
            done={() => {
              mark(false);
              toast("Draft checked");
            }}
          />
          <p>
            Include files attaches your persona’s résumé and supporting files.
          </p>
        </div>
      )}
      {d.error && <p role="alert">{d.error}</p>}
      <Info value={d.fact_check} />
      <Info value={d.spam_check} />
      <Info value={d.policy_preview} />
      <div className="actions">
        {d.status === "pending" && (
          <button
            disabled={dirty || !d.contact_email}
            onClick={() =>
              confirm(
                "Queue this email to " +
                  d.contact_email +
                  " for automatic delivery when sending is enabled?",
              ) && act(path + "/approve", { send_now: false })
            }
          >
            {dirty ? "Save changes first" : "Approve and queue for delivery"}
          </button>
        )}
        {d.status === "approved" && (
          <button
            onClick={() =>
              confirm("Send the saved email to " + d.contact_email + "?") &&
              act(path + "/send", { enforce_window: true }, null, (v) =>
                toast(JSON.stringify(v.result)),
              )
            }
          >
            Send saved email
          </button>
        )}
        {d.status === "approved" && (
          <button onClick={() => act(path, {}, "PUT")}>
            Cancel delivery and edit
          </button>
        )}
        {d.status !== "rejected" && (
          <button onClick={() => act(path + "/reject")}>Reject</button>
        )}
      </div>
    </Box>
  );
}
function Queue() {
  const [filter, select] = state("pending");
  const d = use("drafts?status=" + filter, 15000);
  return (
    <>
      <div className="actions">
        {["pending", "approved", "rejected"].map((s) => (
          <button
            key={s}
            className={s === filter ? "primary" : ""}
            onClick={() => select(s)}
          >
            {title(s)} ({d?.counts?.[s] || 0})
          </button>
        ))}
      </div>
      <List items={d?.drafts} empty={"No " + filter + " drafts."}>
        {(x) => <Draft d={x} />}
      </List>
    </>
  );
}
function Alerts({ go }) {
  const d = use("alerts", 12000);
  return (
    <Box
      name="Recent alerts"
      action={
        <button onClick={() => act("alerts/read-all")}>Mark all read</button>
      }
    >
      <List items={d?.alerts}>
        {(a) => (
          <>
            <Alert a={a} go={go} />
            <div className="actions">
              <button
                onClick={() =>
                  act("alerts/" + a.id + "/snooze", { minutes: 60 })
                }
              >
                Snooze 1h
              </button>
            </div>
          </>
        )}
      </List>
    </Box>
  );
}
function Leads() {
  const d = use("leads", 20000),
    s = use("discovery/status", 8000),
    contacts = use("contacts", 20000);
  return (
    <>
      <div className="pair">
        <Box name="Find startups">
          {s && (
            <Form
              path="discovery/jobs"
              fields={{ source: s.sources, country: "", sector: "" }}
              submit="Start discovery"
            />
          )}
          <List items={s?.jobs.slice(0, 4)} empty="No recent jobs">
            {(j) => (
              <>
                {j.source} · {j.country} <em>{j.status}</em>
                <Info value={j} />
              </>
            )}
          </List>
        </Box>
        <Box name="Add a company">
          <Form
            path="leads"
            fields={{
              company: "",
              website: "url",
              country: "",
              sector: "",
              source_url: "url",
              description: "area",
            }}
            submit="Add lead"
          />
        </Box>
      </div>
      <Box name="Ranked leads">
        <List items={d?.leads}>
          {(a) => (
            <>
              <div className="row">
                <b>{a.company}</b>
                <small>
                  {a.country} · {a.sector}
                </small>
                <em>{Math.round(a.score)} / 100</em>
              </div>
              <p>{a.score_reason || a.description}</p>
              <small>
                {a.source} · {a.source_url} · {a.source_date}
              </small>
              {contacts?.contacts
                .filter((t) => t.lead_id === a.id)
                .map((t) => (
                  <p key={t.id}>
                    {t.name} {t.email} · {t.email_label} · {t.confidence} ·{" "}
                    {t.source_url}
                  </p>
                ))}
              <div className="actions">
                <button onClick={() => act("leads/" + a.id + "/crawl")}>
                  Find contacts
                </button>
                <button onClick={() => act("leads/" + a.id + "/rescore")}>
                  Rescore
                </button>
                <button onClick={() => del("leads/" + a.id)}>Remove</button>
              </div>
            </>
          )}
        </List>
      </Box>
    </>
  );
}
function Campaigns({ go }) {
  const d = use("campaigns"),
    a = use("accounts"),
    p = use("personas"),
    l = use("leads");
  return (
    <>
      <Box name="New campaign">
        <Form
          path="campaigns"
          values={{
            daily_cap: 30,
            sequence_days: "0, 3, 7",
            auto_send_threshold: 85,
          }}
          fields={{
            name: "",
            mode: ["job", "b2b", "partnership", "freelance"],
            persona_id: p?.personas || [],
            account_id: a?.accounts || [],
            daily_cap: "number",
            sequence_days: "",
            goal: "area",
            auto_send: "check",
            auto_send_threshold: "number",
          }}
          submit="Create paused campaign"
        />
      </Box>
      <List items={d?.campaigns}>
        {(c) => (
          <Box>
            <Campaign c={c} />
            <p>
              {c.goal} · {c.mode} · {c.daily_cap} per day ·{" "}
              {c.auto_send ? "Auto-send enabled" : "Approval required"}
            </p>
            <details>
              <summary>Add leads</summary>
              <List items={l?.leads}>
                {(t) => (
                  <button
                    onClick={() =>
                      act(
                        "campaigns/" + c.id + "/leads",
                        { lead_ids: [t.id] },
                        null,
                        (v) => toast(JSON.stringify(v.result)),
                      )
                    }
                  >
                    <Plus />
                    {t.company}
                  </button>
                )}
              </List>
            </details>
            <div className="actions">
              <button
                className="primary"
                onClick={() =>
                  act(
                    "campaigns/" + c.id + "/generate",
                    { limit: 3 },
                    null,
                    () => go("Approval queue"),
                  )
                }
              >
                Generate drafts
              </button>
              <button onClick={() => del("campaigns/" + c.id)}>Remove</button>
            </div>
            <Info value={c.stats} />
          </Box>
        )}
      </List>
    </>
  );
}
function Persona() {
  const d = use("personas"),
    [id, set] = state(""),
    p = d?.personas.find((a) => a.id === id);
  return (
    <Box name="Sender profile">
      <div className="actions">
        <button onClick={() => set("")}>
          <Plus />
          New persona
        </button>
        {d?.personas.map((x) => (
          <button key={x.id} onClick={() => set(x.id)}>
            {x.name}
          </button>
        ))}
      </div>
      <p>
        Separate lists with commas. Choose files to copy into this workspace,
        then save the profile.
      </p>
      <div className="actions">
        {["resume_path", "extra_files"].map((k) => (
          <button
            key={k}
            onClick={async () => {
              const input = document.getElementsByName(k)[0];
              const f = await desktop.importFile(k === "resume_path");
              if (f)
                input.value =
                  k === "resume_path"
                    ? f
                    : [input.value, f].filter(Boolean).join(",");
            }}
          >
            <Plus />
            {k === "resume_path" ? "Choose resume" : "Add attachment"}
          </button>
        ))}
      </div>
      <Form
        key={id}
        path={id ? "personas/" + id : "personas"}
        values={p}
        method={id ? "PUT" : "POST"}
        fields={{
          name: "",
          full_name: "",
          email: "email",
          phone: "",
          location: "",
          links: "",
          skills: "",
          do_not_say: "",
          pitch: "area",
          resume_text: "area",
          tone_samples: "area",
          resume_path: "",
          extra_files: "",
          is_default: "check",
        }}
        done={(v) => {
          set(v.persona.id);
          act("onboarding/complete");
        }}
      />
    </Box>
  );
}
function GmailSetup({ redirect }) {
  const [passwordMode, setPasswordMode] = state(false);
  const [message, setMessage] = state("");
  return (
    <Box name="Connect Gmail">
      <p>
        Connecting starts inbox monitoring. ColdPilot downloads unread messages
        and marks them as read in Gmail, even in dry run.
      </p>
      <div className="actions">
        <button
          className={!passwordMode ? "primary" : ""}
          onClick={() => {
            setPasswordMode(false);
            setMessage("");
          }}
        >
          Google sign-in
        </button>
        <button
          className={passwordMode ? "primary" : ""}
          onClick={() => {
            setPasswordMode(true);
            setMessage("");
          }}
        >
          App password
        </button>
      </div>
      {passwordMode ? (
        <>
          <p>
            For personal Gmail accounts with 2-Step Verification. Use this
            option only if Google offers App passwords for your account.
          </p>
          <button onClick={() => control("google-settings", "passwords")}>
            Open Google App passwords <ArrowRight />
          </button>
          <p>
            Create an app password named ColdPilot. Enter the 16 characters
            below. Never enter your regular Google password.
          </p>
          <Form
            key="gmail-password"
            path="accounts/gmail/app-password"
            fields={{ email: "email", app_password: "password" }}
            submit="Check and connect Gmail"
            done={() =>
              setMessage(
                "Gmail connected. Both incoming and outgoing logins passed.",
              )
            }
          />
          <small>
            Checks IMAP and SMTP over TLS without sending email. Successful
            sign-in saves the app password in your encrypted vault and enables
            inbox monitoring.
          </small>
        </>
      ) : (
        <>
          <p>
            Use your own Google Cloud OAuth client. ColdPilot needs Gmail access
            to read replies and send approved mail.
          </p>
          <details>
            <summary>
              Google blocked access or says the app is in testing
            </summary>
            <p>
              For a personal test project, select External under Audience and
              add your Gmail address to Test users. Use that account when
              signing in. Check that Data Access includes
              https://mail.google.com/.
            </p>
            <div className="actions">
              <button onClick={() => control("google-settings", "audience")}>
                Audience
              </button>
              <button onClick={() => control("google-settings", "clients")}>
                OAuth clients
              </button>
            </div>
            <p>
              If Google blocks the app, stop the sign-in and check the project
              with its owner. Keep your account protections on.
            </p>
          </details>
          <p>
            For a Web client, register this exact redirect URI. Google opens it
            automatically after sign-in.
          </p>
          <code>{redirect}</code>
          <Form
            key="gmail-oauth"
            path="oauth/gmail/start"
            fields={{ client_id: "", client_secret: "password" }}
            submit="Continue to Google"
            done={(v) => {
              control("oauth", v.auth_url);
              setMessage(
                "Finish in your browser and keep ColdPilot open. Your account will appear above after approval.",
              );
            }}
          />
        </>
      )}
      {message && <p role="status">{message}</p>}
    </Box>
  );
}
function Accounts() {
  const data = use("accounts", 12000),
    c = use("cloud/status", 20000),
    [test, result] = state();
  return (
    <>
      <Box name="Sender accounts">
        <List items={data?.accounts}>
          {(a) => (
            <>
              <div className="row">
                <b>{a.email}</b>
                <em>{a.status}</em>
                <button
                  onClick={() =>
                    act("accounts/" + a.id + "/test", {}, null, result)
                  }
                >
                  Test connection
                </button>
                <button onClick={() => del("accounts/" + a.id)}>Remove</button>
              </div>
              <Form
                path={"accounts/" + a.id}
                method="PATCH"
                values={a}
                fields={{
                  daily_cap: "number",
                  warmup_enabled: "check",
                  signature: "area",
                }}
              />
            </>
          )}
        </List>
        {test && <pre>{JSON.stringify(test, null, 2)}</pre>}
      </Box>
      <div className="pair">
        <GmailSetup redirect={data?.gmail_redirect_uri} />
        <Box name="Writing providers">
          <Form
            path="cloud/keys"
            fields={{ provider: ["groq", "gemini"], key: "password" }}
            submit="Add key"
          />
          <Quota data={c?.quota} />
          {["groq", "gemini"].map((p) =>
            c?.keys?.[p]?.map((k) => (
              <button
                key={k.key_id}
                onClick={() => del("cloud/keys/" + p + "/" + k.key_id)}
              >
                Remove {p} {k.hint}
              </button>
            )),
          )}
          <button onClick={() => act("cloud/refresh-models", { force: true })}>
            Refresh available models
          </button>
          <Info value={c?.models} />
        </Box>
      </div>
      <Box name="IMAP and SMTP">
        <Form
          path="accounts"
          values={{
            smtp_port: 587,
            imap_port: 993,
            imap_ssl: true,
            warmup_enabled: true,
            daily_cap: 30,
            timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
          }}
          fields={{
            name: "",
            email: "email",
            username: "",
            password: "password",
            imap_host: "",
            imap_port: "number",
            imap_ssl: "check",
            smtp_host: "",
            smtp_port: "number",
            smtp_ssl: "check",
            timezone: "",
            daily_cap: "number",
            warmup_enabled: "check",
            signature: "area",
          }}
          submit="Connect account"
        />
      </Box>
    </>
  );
}
function Analytics() {
  const d = use("stats/ab");
  return (
    <Box name="Template performance">
      {d && (
        <>
          <div className="stats">
            {["sent", "replies", "positive_replies", "bounces"].map((k) => (
              <div key={k}>
                {title(k)}
                <strong>{d[k]}</strong>
              </div>
            ))}
          </div>
          <List
            items={Object.entries(d.groups).map(([variant, g]) => ({
              variant,
              ...g,
            }))}
            empty="Template results appear after your first sends."
          >
            {(x) => (
              <div className="actions">
                {Object.entries(x).map(([k, v]) => (
                  <span key={k}>
                    {title(k)} <b>{String(v)}</b>
                  </span>
                ))}
              </div>
            )}
          </List>
        </>
      )}
    </Box>
  );
}
function Deliverability() {
  const d = use("deliverability/history"),
    [res, set] = state();
  return (
    <>
      <Box name="Check sender domain">
        <Form
          path="deliverability/check"
          fields={{ domain: "", dkim_selectors: "", run_dnsbl: "check" }}
          values={{ run_dnsbl: true }}
          transform={(x) => ({
            ...x,
            dkim_selectors: x.dkim_selectors
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean),
          })}
          submit="Run DNS checks"
          done={(v) => set(v.result)}
        />
        {res && <pre>{JSON.stringify(res, null, 2)}</pre>}
      </Box>
      <Box name="Previous checks">
        <List items={d?.history}>
          {(a) => (
            <>
              {a.domain} · {a.checked_at}
              <Info value={a} />
            </>
          )}
        </List>
      </Box>
    </>
  );
}
function Logs() {
  const d = use("logs", 12000);
  return (
    <Box name="Application log">
      <List items={d?.entries}>
        {(e) => (
          <>
            {e.level} · {e.component} · {e.message || String(e)}
            <Info value={e} />
          </>
        )}
      </List>
    </Box>
  );
}
function Preferences({ names, settings, extra = {} }) {
  return (
    settings && (
      <Form
        path="settings"
        method="PATCH"
        fields={Object.fromEntries(
          names
            .split(" ")
            .map((k) => [
              k,
              extra[k] ||
                { boolean: "check", number: "number" }[typeof settings[k]] ||
                "",
            ]),
        )}
        values={settings}
      />
    )
  );
}
function Config() {
  const d = use("settings"),
    folder = use("data-folder/status"),
    [report, set] = state(),
    [email, person] = state("");
  return (
    <>
      <Box name="Delivery limits">
        <Preferences
          settings={d}
          names="send_window_start send_window_end random_delay_min_s random_delay_max_s poll_interval_s country_blocklist"
        />
      </Box>
      <Box name="Automatic replies">
        <p>
          Checked categories can send without review when live delivery is on.
          Low confidence, sensitive wording and high spam risk require review.
          Automatic replies skip attachments.
        </p>
        <div className="actions">
          {d &&
            ["interested", "question", "meeting_request"].map((category) => {
              const enabled = d.auto_reply_categories || [];
              const checked = enabled.includes(category);
              return (
                <label key={category}>
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => {
                      if (
                        !checked &&
                        !confirm(
                          "Allow automatic replies to " +
                            title(category) +
                            " emails without manual review?",
                        )
                      )
                        return;
                      act(
                        "settings",
                        {
                          auto_reply_categories: checked
                            ? enabled.filter((c) => c !== category)
                            : [...enabled, category],
                        },
                        "PATCH",
                      );
                    }}
                  />{" "}
                  {title(category)}
                </label>
              );
            })}
        </div>
      </Box>
      <Box name="Discovery">
        <Preferences
          settings={d && { auto_discovery: true, ...d }}
          names="auto_discovery discovery_countries discovery_sectors target_roles discovery_interval_min max_pages_per_domain per_domain_delay_s smtp_rcpt_check"
        />
      </Box>
      <Box name="Privacy and writing">
        <Preferences
          settings={d}
          names="local_only redact_cloud cloud_writing_enabled"
        />
      </Box>
      <Box name="Notifications">
        <p>
          JARVIS announces new replies to sent messages. Quiet hours silence the
          voice, including for VIPs.
        </p>
        {d && (
          <button
            aria-pressed={d.alerts_spoken}
            onClick={() =>
              act("settings", { alerts_spoken: !d.alerts_spoken }, "PATCH")
            }
          >
            {d.alerts_spoken ? <Volume2 /> : <VolumeX />}
            {d.alerts_spoken ? "Mute JARVIS" : "Enable JARVIS reply alerts"}
          </button>
        )}
        <Preferences
          settings={d}
          names="alerts_toast alerts_telegram telegram_chat_id alerts_ntfy ntfy_topic quiet_hours_enabled quiet_hours_start quiet_hours_end daily_digest_time vip_domains vip_emails"
        />
      </Box>
      <Box name="Encrypted credentials">
        <Form
          method="PATCH"
          path="settings"
          fields={{
            telegram_bot_token: "password",
            github_token: "password",
            companies_house_key: "password",
            opencorporates_key: "password",
            producthunt_token: "password",
          }}
          transform={(x) =>
            Object.fromEntries(Object.entries(x).filter(([, v]) => v))
          }
        />
      </Box>
      <Box name="Suppression and privacy">
        <Form
          path="suppression"
          fields={{ email: "email", reason: "" }}
          submit="Suppress address"
        />
        <div className="actions">
          <input
            type="email"
            placeholder="Address to forget"
            value={email}
            onChange={(e) => person(e.target.value)}
          />
          <button
            onClick={() =>
              email && del("inbox/people/" + encodeURIComponent(email))
            }
          >
            Forget person
          </button>
        </div>
      </Box>
      <Box name="Data folder">
        <code>{folder?.root}</code>
        {folder?.windows_links?.length ? (
          <>
            <p>Windows shortcuts created by the installer</p>
            {folder.windows_links.map((link) => (
              <p key={link}>
                <code>{link}</code>
              </p>
            ))}
          </>
        ) : (
          <p>Portable mode. No Windows shortcuts or startup entries.</p>
        )}
        <p>A verified move leaves the original folder intact.</p>
        <Form
          path="data-folder/move"
          fields={{ new_root: "" }}
          ask="Copy to an empty folder and restart? Pause all jobs first."
          submit="Verify & move"
          done={(res) => control("restart", res.new_root)}
        />
        <div className="actions">
          {folder?.pending_old_root && (
            <button
              onClick={() =>
                confirm(
                  "Permanently remove the previous installation and its data at " +
                    folder.pending_old_root +
                    "?",
                ) && act("data-folder/cleanup-old", { confirm: true })
              }
            >
              Delete previous installation
            </button>
          )}
          <button onClick={() => act("leak-audit/reset", {}, null, set)}>
            Start audit
          </button>
          <button onClick={() => act("leak-audit/check", {}, null, set)}>
            Check for leaks
          </button>
        </div>
        {report && (
          <>
            <p role="status">
              {report.has_baseline
                ? "Baseline saved. Use the app, then check for leaks."
                : !report.complete
                  ? "Incomplete scan. Check the errors and scanned folders below."
                  : report.clean
                    ? "No changes detected in the scanned locations."
                    : "Changes detected. Other programs may also have changed these locations."}
            </p>
            <pre>{JSON.stringify(report, null, 2)}</pre>
          </>
        )}
      </Box>
    </>
  );
}
let speaking,
  sequence = 0;
function stopAudio() {
  sequence++;
  speaking?.pause();
  speaking?.dispatchEvent(new Event("ended"));
}
async function speak(text) {
  stopAudio();
  let id = sequence;
  try {
    for (const part of text.split(/(?<=[.!?])\s+/).filter(Boolean)) {
      if (id !== sequence) return;
      const blob = await api("voice/tts", {
        text: part,
        ...(widget ? { voice: "bm_george" } : {}),
      });
      if (id !== sequence) return;
      const url = URL.createObjectURL(blob);
      try {
        speaking = new Audio(url);
        await new Promise((resolve, reject) => {
          speaking.onended = resolve;
          speaking.onerror = () => reject(Error("Playback failed"));
          speaking.play().catch(reject);
        });
      } finally {
        URL.revokeObjectURL(url);
      }
    }
  } catch (e) {
    toast(e.message, true);
  }
}
function MicButton({ receive }) {
  const rec = ref(),
    [recording, set] = state(false),
    [busy, wait] = state(false);
  async function toggle() {
    if (busy) return;
    if (recording) {
      rec.current.stop();
      set(false);
      return;
    }
    stopAudio();
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const r = (rec.current = new MediaRecorder(stream)),
        chunks = [];
      r.ondataavailable = (e) => chunks.push(e.data);
      r.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        wait(true);
        let body = new FormData();
        body.append("file", new Blob(chunks), "speech.webm");
        try {
          const res = await api("voice/transcribe", body);
          if (res.text) receive(res.text);
          else toast("No speech detected");
        } catch (e) {
          toast(e.message, true);
        } finally {
          wait(false);
        }
      };
      r.start();
      set(true);
    } catch (e) {
      toast(e.message, true);
    }
  }
  effect(
    () => () => {
      rec.current?.stream.getTracks().forEach((t) => t.stop());
    },
    [],
  );
  effect(() =>
    widget
      ? desktop?.listen("mic", (event) => {
          if (event === "release" && !recording) return;
          toggle();
        })
      : undefined,
  );
  return (
    <button
      type="button"
      disabled={busy}
      className={recording ? "danger mic-active" : ""}
      onClick={toggle}
    >
      {recording ? <Square /> : <Mic />}
      {busy ? "Transcribing…" : recording ? "Stop" : "Speak"}
    </button>
  );
}
function Switcher({ w }) {
  return (
    <select
      aria-label="Assistant model"
      value={w?.models.find((m) => m.active_assistant)?.id || ""}
      onChange={(e) =>
        act("models/switch", { slot: "assistant", model_id: e.target.value })
      }
    >
      <option value="">Select downloaded model</option>
      {w?.models.map((m) => (
        <option value={m.id} key={m.id}>
          {m.name}
        </option>
      ))}
    </select>
  );
}
function Chat() {
  const d = use("assistant/history", 6000),
    w = use("widget/state", 12000),
    [q, set] = state(""),
    [busy, wait] = state(false),
    end = ref();
  effect(() => {
    const history = end.current?.parentElement;
    if (history) history.scrollTop = history.scrollHeight;
  }, [d?.messages.length, busy]);
  async function send(text, voice = false) {
    if (!text.trim() || busy) return;
    wait(true);
    set("");
    const res = await act(
      "assistant/message",
      { text, via_voice: voice },
      null,
      () => {},
    );
    wait(false);
    if (res && voice) speak(res.reply);
  }
  return (
    <Box
      name={
        widget ? (
          ""
        ) : (
          <span className="assistant-title">
            {!!d?.messages.length && <Orb small speaking={busy} />}JARVIS
          </span>
        )
      }
      action={<Switcher w={w} />}
    >
      <div className="history">
        {!d?.messages.length && (
          <>
            {widget ? <Bot size={28} /> : <Orb />}
            <h3>What would you like to check?</h3>
            {[
              "Did I get any replies?",
              "Anything important today?",
              "How many emails went out this week?",
            ].map((x) => (
              <button key={x} onClick={() => send(x)}>
                {x}
              </button>
            ))}
          </>
        )}
        {d?.messages
          .filter((m) => ["user", "assistant"].includes(m.role))
          .map((m) => (
            <p key={m.id} className={"body " + m.role}>
              {m.content}
            </p>
          ))}
        {busy && (
          <div role="status" className="loading">
            Thinking…
          </div>
        )}
        <div ref={end} />
      </div>
      {d?.pending && (
        <div className="actions">
          {[true, false].map((b) => (
            <button
              key={String(b)}
              onClick={() => act("assistant/confirm", { confirmed: b })}
            >
              {b ? "Confirm" : "Cancel"}
            </button>
          ))}
        </div>
      )}
      <div className="actions">
        <input
          disabled={busy}
          placeholder={busy ? "Working…" : "Ask JARVIS"}
          value={q}
          onChange={(e) => set(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && send(q)}
        />
        <MicButton receive={(t) => send(t, true)} />
        <button className="primary" onClick={() => send(q)}>
          <Send />
        </button>
      </div>
    </Box>
  );
}
function Models() {
  const d = use("models/status", 6000),
    s = use("settings"),
    ar = use("arena/status", 9000),
    v = use("voice/status"),
    [tier, set] = state("All"),
    [chosen, pick] = state([]),
    [speech, transcript] = state("ColdPilot is ready.");
  if (!d) return <p>Reading model catalog…</p>;
  const swap = (model_id, slot) => act("models/switch", { slot, model_id }),
    best = ar?.latest?.recommendation;
  return (
    <>
      <Box
        name="Local models"
        action={<button onClick={() => act("models/unload")}>Unload</button>}
      >
        <p>
          {d.hardware.gpu_name || "CPU"} · {d.hardware.vram_gb} GB VRAM ·{" "}
          {d.hardware.ram_gb} GB RAM
        </p>
        {["assistant", "triage"].map((k) => (
          <p key={k}>
            {title(k)} · {d.slots[k].effective_name || d.slots[k].configured} ·{" "}
            {d.slots[k].running ? "Running" : "Idle"}
          </p>
        ))}
        <div className="actions">
          {["All", "1B", "2B", "3B", "4B"].map((k) => (
            <button
              key={k}
              className={tier === k ? "primary" : ""}
              onClick={() => set(k)}
            >
              {k}
            </button>
          ))}
        </div>
        {d.downloads.tasks.map((t) => (
          <div key={t.task_id}>
            {t.catalog_id || t.filename} · {t.status}{" "}
            <progress value={t.progress || 0} />
            {t.error}
            {t.status === "downloading" && (
              <button
                onClick={() => act("models/downloads/" + t.task_id + "/pause")}
              >
                Pause
              </button>
            )}
            {t.status === "paused" && (
              <button
                onClick={() =>
                  act("models/download", {
                    catalog_id: t.catalog_id,
                    task_id: t.task_id,
                  })
                }
              >
                Resume
              </button>
            )}
          </div>
        ))}
        <List items={d.models.filter((m) => tier === "All" || m.tier === tier)}>
          {(m) => (
            <>
              <div className="row">
                <b>{m.name}</b>
                <em>{m.tier}</em>
                <small>{m.license}</small>
                {m.vram_gb <= d.hardware.vram_gb
                  ? "Fits GPU"
                  : m.ram_gb <= d.hardware.ram_gb
                    ? "Fits RAM"
                    : "High memory"}
              </div>
              <p>
                {m.downloaded
                  ? (m.installed_size_bytes / 2 ** 30).toFixed(2)
                  : m.size_gb}{" "}
                GB · {m.vram_gb} GB VRAM · {m.context_length} context ·{" "}
                {m.tps || "—"} tokens/s
              </p>
              {m.downloaded ? (
                <div className="actions">
                  <button onClick={() => swap(m.id, "triage")}>
                    Use for triage
                  </button>
                  {m.tier !== "1B" && (
                    <button
                      onClick={() => {
                        if (
                          m.params_b >= 3 ||
                          confirm(
                            "Tool calling can be unreliable below 3B. Continue?",
                          )
                        )
                          swap(m.id, "assistant");
                      }}
                    >
                      Use for assistant
                    </button>
                  )}
                  <button
                    onClick={() =>
                      del(
                        "models/installed/" +
                          (d.downloads.installed.find(
                            (x) => x.catalog_id === m.id,
                          )?.id || m.id),
                      )
                    }
                  >
                    Delete
                  </button>
                </div>
              ) : (
                <button
                  onClick={() => act("models/download", { catalog_id: m.id })}
                >
                  Download {m.quant}
                </button>
              )}
            </>
          )}
        </List>
        <Info value={d.last_switch} />
      </Box>
      <Box name="Import GGUF">
        <Form
          path="models/download-url"
          fields={{ url: "url", name: "", sha256: "" }}
          submit="Download from Hugging Face"
        />
        <input
          type="file"
          accept=".gguf"
          onChange={(e) => {
            const f = e.target.files[0];
            if (f) {
              let body = new FormData();
              body.append("file", f);
              act("models/custom/local", body);
            }
          }}
        />
        <p>Choose a local GGUF to validate and test.</p>
      </Box>
      <Box name="Model Arena">
        {d.models
          .filter((m) => m.downloaded)
          .map((m) => (
            <label key={m.id}>
              <input
                type="checkbox"
                checked={chosen.includes(m.id)}
                onChange={(e) =>
                  pick(
                    e.target.checked
                      ? [...chosen, m.id]
                      : chosen.filter((k) => k !== m.id),
                  )
                }
              />
              {m.name}
            </label>
          ))}
        <button
          disabled={!chosen.length || ar?.running}
          onClick={() => act("arena/run", { model_ids: chosen })}
        >
          {ar?.running ? "Evaluating…" : "Evaluate selected models"}
        </button>
        {best && (
          <>
            <p>{best.reason}</p>
            <button
              onClick={async () => {
                if ((await swap(best.model, "triage")) && best.tools_ok)
                  swap(best.model, "assistant");
              }}
            >
              Apply recommendation
            </button>
          </>
        )}
        <List
          items={ar?.latest?.ranked || []}
          empty="Run a comparison to see results."
        >
          {(m) => (
            <>
              {m.model} · {(100 * m.accuracy).toFixed(1)}% accuracy · {m.tps}{" "}
              tokens/s
              <Info value={m} />
            </>
          )}
        </List>
        <Info value={ar?.history} />
      </Box>
      <Box name="Voice and inference">
        <Preferences
          settings={s}
          names="stt_engine stt_model stt_vad tts_voice tts_speed tts_volume assistant_thinking factcheck_thinking context_length"
          extra={{
            stt_engine:
              v?.stt.engines.filter((e) => e.installed).map((e) => e.id) || [],
          }}
        />
        <div className="actions">
          <button onClick={() => act("voice/download-kokoro")}>
            Download Kokoro
          </button>
          <button onClick={() => act("voice/download-piper")}>
            Download Piper fallback
          </button>
          <MicButton receive={transcript} />
          <button onClick={() => speak(speech)}>Play test</button>
          <button onClick={stopAudio}>Stop</button>
        </div>
        <input value={speech} onChange={(e) => transcript(e.target.value)} />
        <Info value={v} />
      </Box>
    </>
  );
}
function Notifications() {
  const w = use("widget/state", 4500),
    s = use("settings"),
    seen = ref(null);
  effect(() => {
    const a = w?.latest_alert;
    if (!s || !a || !w.flash || w.flash.id !== a.id || seen.current === a.id)
      return;
    seen.current = a.id;
    if (s.alerts_toast) control("notify", a);
  }, [w, s]);
  return null;
}
function Orb({ small = false, speaking = false }) {
  const canvas = ref(null),
    active = ref(false);
  active.current = speaking;
  effect(() => startOrb(canvas.current, small, () => active.current), [small]);
  return (
    <canvas
      ref={canvas}
      className="orb"
      width={300}
      height={300}
      aria-hidden="true"
    />
  );
}
function Jarvis({ voice, collapsed, expand }) {
  const [playing, setPlaying] = state(false),
    [compact, setCompact] = state(false),
    [saving, save] = state(false),
    player = ref(null),
    fetching = ref(false),
    enabled = ref(false);
  enabled.current = voice?.enabled && !voice?.quiet;
  function stop() {
    player.current?.pause();
    player.current = null;
    setPlaying(false);
  }
  function play(count, volume) {
    stop();
    const sound = new Audio(count > 1 ? repliesClip : replyClip);
    sound.volume = Math.min(1, Math.max(0, volume ?? 0.9));
    player.current = sound;
    setPlaying(true);
    sound.onended = () => {
      if (player.current === sound) stop();
    };
    sound.play().catch(() => {
      if (player.current !== sound) return;
      stop();
      toast(
        "Voice playback failed. Check your audio output and try Preview.",
        true,
      );
    });
  }
  effect(
    () => () => {
      enabled.current = false;
      player.current?.pause();
    },
    [],
  );
  effect(() => {
    if (!enabled.current) stop();
  }, [voice?.enabled, voice?.quiet]);
  effect(() => {
    if (
      !voice?.pending ||
      fetching.current ||
      playing ||
      document.querySelector(".widget .mic-active")
    )
      return;
    fetching.current = true;
    api("widget/reply-notice", {})
      .then(({ count, volume }) => {
        if (count && enabled.current) play(count, volume);
      })
      .catch((e) => toast(e.message, true))
      .finally(() => {
        fetching.current = false;
      });
  }, [voice]);
  async function toggle() {
    save(true);
    if (voice.enabled) {
      enabled.current = false;
      stop();
    }
    await act("settings", { alerts_spoken: !voice.enabled }, "PATCH", () => {});
    save(false);
  }
  const status = playing
    ? "Speaking"
    : !voice
      ? "Connecting"
      : !voice.enabled
        ? "Voice muted"
        : voice.quiet
          ? "Quiet hours"
          : "Reply alerts on";
  if (collapsed)
    return (
      <button
        className="bubble-orb"
        aria-label="Expand JARVIS"
        onClick={expand}
      >
        <Orb small speaking={playing} />
      </button>
    );
  return (
    <div
      className={
        "jarvis" + (compact ? " compact" : "") + (playing ? " speaking" : "")
      }
    >
      <button
        className="orb-stage"
        aria-label={compact ? "Enlarge orb" : "Minimize orb"}
        onClick={() => setCompact(!compact)}
      >
        <Orb speaking={playing} />
        {compact ? <Maximize2 /> : <Minimize2 />}
      </button>
      <div className="voice-info">
        <strong>JARVIS</strong>
        <span className={enabled.current ? "online" : ""} role="status">
          {status}
        </span>
      </div>
      <button
        aria-label={playing ? "Stop preview" : "Preview reply voice"}
        disabled={!voice}
        onClick={() => (playing ? stop() : play(1, voice.volume))}
      >
        {playing ? <Square /> : <Play />}
        {playing ? "Stop" : "Preview"}
      </button>
      <button
        disabled={!voice || saving}
        aria-label="Spoken reply alerts"
        aria-pressed={!!voice?.enabled}
        title={voice?.enabled ? "Mute reply alerts" : "Enable reply alerts"}
        onClick={toggle}
      >
        {voice?.enabled ? <Volume2 /> : <VolumeX />}
      </button>
    </div>
  );
}
function Widget() {
  const w = use("widget/state", 4000),
    [bubble, set] = state(false);
  const toggle = () => {
    control("collapse", !bubble);
    set(!bubble);
  };
  return (
    <div
      className={
        "widget " + (w?.flash ? "flash " : "") + (bubble ? "collapsed" : "")
      }
    >
      {!bubble && (
        <div className="row drag">
          <>
            <b>
              <Send /> ColdPilot
            </b>
            <button
              aria-label="Collapse widget"
              title="Collapse"
              onClick={toggle}
            >
              <Minus />
            </button>
            <button
              aria-label="Dock widget"
              title="Dock"
              onClick={() => control("dock")}
            >
              <PanelRight />
            </button>
            <button
              aria-label="Open ColdPilot"
              title="Open ColdPilot"
              onClick={() => control("main", ["Dashboard"])}
            >
              <PanelRightOpen />
            </button>
          </>
        </div>
      )}
      <Jarvis voice={w?.jarvis} collapsed={bubble} expand={toggle} />
      <div hidden={bubble}>
        <div className="voice-stats">
          <span title="Today">
            {w?.today.sent ?? 0} sent · {w?.today.replies ?? 0} replies
          </span>
          <button onClick={() => control("main", ["Alerts"])}>
            {w?.unread_important ?? 0} important
          </button>
          <button
            onClick={() => control("main", ["Inbox", w?.jarvis?.thread_id])}
          >
            {w?.jarvis?.thread_id ? "Latest reply" : "Inbox"} <ArrowRight />
          </button>
        </div>
        {w?.latest_alert && (
          <div className="voice-alert">
            <Alert a={w.latest_alert} go={(...args) => control("main", args)} />
          </div>
        )}
        <Chat />
        <Switcher w={w} />
        {w?.campaigns.map((c) => (
          <Campaign key={c.id} c={c} />
        ))}
        <Quota data={w?.quota} />
      </div>
    </div>
  );
}
const views = [
  Dashboard,
  Mail,
  Queue,
  Alerts,
  Leads,
  Campaigns,
  Analytics,
  Chat,
  Persona,
  Accounts,
  Models,
  Deliverability,
  Config,
  Logs,
];
function usePreference(key, initial) {
  const [value, set] = state(() => localStorage.getItem(key) || initial);
  React.useLayoutEffect(() => {
    document.documentElement.dataset[key] = value;
  }, [key, value]);
  effect(() => {
    const sync = (e) => {
      if (e.key === key) set(e.newValue || initial);
    };
    window.addEventListener("storage", sync);
    return () => window.removeEventListener("storage", sync);
  }, [key, initial]);
  return [
    value,
    (next) => {
      localStorage.setItem(key, next);
      set(next);
    },
  ];
}
function App() {
  const [theme, setTheme] = usePreference("theme", "dark"),
    [motion, setMotion] = usePreference(
      "motion",
      matchMedia("(prefers-reduced-motion: reduce)").matches ? "off" : "on",
    ),
    [jump, toggleJump] = state(false);

  effect(() => {
    const channel = new BroadcastChannel("coldpilot-session");
    const changed = (event) => {
      if (!event.detail?.remote) channel.postMessage("refresh");
    };
    window.addEventListener("refresh", changed);
    channel.onmessage = () =>
      window.dispatchEvent(
        new CustomEvent("refresh", { detail: { remote: true } }),
      );
    return () => {
      window.removeEventListener("refresh", changed);
      channel.close();
    };
  }, []);
  const [[page, id], nav] = state(["Dashboard"]),
    [message, msg] = state(null),
    timer = ref();
  refresh = () => window.dispatchEvent(new Event("refresh"));
  toast = (text, bad = false) => {
    clearTimeout(timer.current);
    msg({ text, bad });
    timer.current = setTimeout(() => msg(null), bad ? 11000 : 3100);
  };
  const d = use("dashboard", 15000),
    go = (p, i) => {
      nav([p, i]);
      window.scrollTo(0, 0);
    };
  effect(() => desktop?.listen("navigate", (args) => go(...args)), []);
  effect(() => {
    if (widget || !d?.vault.unlocked) {
      toggleJump(false);
      return;
    }
    const shortcut = (e) => {
      if (e.ctrlKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (!e.repeat) toggleJump((open) => !open);
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [d?.vault.unlocked]);
  const Page = views[Object.keys(pages).indexOf(page)];
  const notice = message && (
    <button
      className={"toast " + (message.bad ? "danger" : "")}
      onClick={() => msg(null)}
    >
      {message.bad ? <CircleAlert /> : <CircleCheck />}
      <span role="status">{message.text}</span>
      <X />
    </button>
  );
  if (!d) return <center>Opening ColdPilot…{notice}</center>;
  if (!d.vault.unlocked)
    return (
      <div className="gate">
        <Box>
          <div className="gate-art">
            <Flight />
          </div>
          <div className="logo">
            <Send /> ColdPilot
          </div>
          <h1>
            {d.vault.exists
              ? "Unlock your workspace"
              : "Create your private workspace"}
          </h1>
          <p>
            {d.vault.exists
              ? "Enter your vault passphrase to continue."
              : "Choose a passphrase of at least eight characters. It protects your API keys and mail credentials. Keep a copy somewhere safe."}
          </p>
          <Form
            path={"vault/" + (d.vault.exists ? "unlock" : "init")}
            fields={{ passphrase: "password", remember: "check" }}
            submit={d.vault.exists ? "Unlock" : "Create vault"}
          />
          <small>Remember uses Windows encryption on this PC.</small>
        </Box>
        {notice}
      </div>
    );
  if (widget)
    return (
      <>
        <Widget />
        {notice}
      </>
    );
  return (
    <>
      <Notifications />
      {jump && (
        <Jump d={d} pages={pages} go={go} close={() => toggleJump(false)} />
      )}
      <aside>
        <div className="logo">
          <Send /> ColdPilot
        </div>
        <nav>
          {Object.entries(pages).map(([p, Icon], i) => (
            <React.Fragment key={p}>
              {[0, 4, 8].includes(i) && (
                <small>
                  {{ 0: "Workspace", 4: "Outreach", 8: "Configuration" }[i]}
                </small>
              )}
              <button
                aria-current={p === page ? "page" : undefined}
                className={p === page ? "active" : ""}
                onClick={() => go(p)}
              >
                <Icon />
                {p}
                {p === "Inbox" && !!d.counts.unread_threads && (
                  <em>{d.counts.unread_threads}</em>
                )}
                {p === "Approval queue" && !!d.counts.pending_approvals && (
                  <em>{d.counts.pending_approvals}</em>
                )}
              </button>
            </React.Fragment>
          ))}
        </nav>
        <div className="preferences">
          <button
            title={theme === "dark" ? "Use light theme" : "Use dark theme"}
            aria-label="Light theme"
            aria-pressed={theme === "light"}
            onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
          >
            {theme === "dark" ? <Sun /> : <Moon />}
          </button>
          <button
            title={motion === "on" ? "Reduce motion" : "Enable animations"}
            aria-label="Animations"
            aria-pressed={motion === "on"}
            onClick={() => setMotion(motion === "on" ? "off" : "on")}
          >
            <Sparkles />
          </button>
          <button onClick={() => act("vault/lock")}>
            <Lock />
            Lock vault
          </button>
        </div>
      </aside>
      <main>
        <header>
          <h1>{page}</h1>
          <button
            className="jump-trigger"
            onClick={() => toggleJump(true)}
            title="Quick navigation (Ctrl K)"
          >
            <Search />
            <span>Jump to…</span>
            <kbd>Ctrl K</kbd>
          </button>
          <button
            onClick={(e) => {
              if (motion === "on")
                e.currentTarget.firstElementChild.animate(
                  [{ transform: "rotate(0)" }, { transform: "rotate(360deg)" }],
                  500,
                );
              refresh();
            }}
            title="Refresh"
          >
            <RefreshCw />
          </button>
          <button onClick={() => control("widget")}>
            <PanelRightOpen />
            Widget
          </button>
          <button
            className={d.dry_run ? "dry" : "danger"}
            onClick={() => {
              if (
                !d.dry_run ||
                confirm(
                  "Allow real email sends from approved drafts and enabled automations?",
                )
              )
                act("dry-run", { on: !d.dry_run });
            }}
          >
            {d.dry_run ? "Dry run" : "Live sending"}
          </button>
          <button
            className={d.kill_switch ? "danger" : "kill"}
            onClick={() => {
              if (!d.kill_switch || confirm("Release the global kill switch?"))
                act("kill-switch", { on: !d.kill_switch });
            }}
          >
            <Power />
            {d.kill_switch ? "Resume" : "Kill switch"}
          </button>
        </header>
        <div className="view" key={page === "Inbox" ? page : page + id}>
          <Page d={d} id={id} go={go} />
        </div>
      </main>
      {notice}
    </>
  );
}
createRoot(document.getElementById("root")).render(<App />);
