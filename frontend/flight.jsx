import React, { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  CalendarDays,
  Check,
  ChevronRight,
  ClipboardCheck,
  CornerDownLeft,
  Inbox,
  MailPlus,
  Reply,
  Search,
  Send,
  Users,
  X,
} from "lucide-react";

// The light over the peaks, paper folds, flight path and moving clouds are
// independent vectors. No remote image, tracking pixel or video is loaded.
export function Flight() {
  return (
    <svg
      className="flight"
      viewBox="0 0 900 252"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <radialGradient
          id="sky"
          cx=".72"
          cy=".72"
          r=".86"
          gradientTransform="translate(0 .1) scale(1 .74)"
        >
          <stop stopColor="#fff0ab" />
          <stop offset=".18" stopColor="#ffb054" />
          <stop offset=".46" stopColor="#ee733a" />
          <stop offset=".72" stopColor="#a04b4f" />
          <stop offset="1" stopColor="#292946" />
        </radialGradient>
        <linearGradient id="twilight" x2="0" y2="1">
          <stop stopColor="#151a31" />
          <stop offset=".44" stopColor="#815067" />
          <stop offset=".76" stopColor="#ff9750" />
          <stop offset="1" stopColor="#f4b06c" />
        </linearGradient>
        <radialGradient id="sunlight">
          <stop stopColor="#fff5b7" />
          <stop offset=".3" stopColor="#ffdb78" stopOpacity=".7" />
          <stop offset="1" stopColor="#ff9542" stopOpacity="0" />
        </radialGradient>
        <linearGradient id="fade">
          <stop stopColor="#181d2a" />
          <stop offset=".19" stopColor="#181d2a" stopOpacity=".98" />
          <stop offset=".4" stopColor="#181d2a" stopOpacity=".61" />
          <stop offset=".66" stopColor="#181d2a" stopOpacity="0" />
        </linearGradient>
        <linearGradient id="shadow" x2="0" y2="1">
          <stop stopColor="#ffe9bd" />
          <stop offset="1" stopColor="#ff9651" />
        </linearGradient>
        <linearGradient id="snow">
          <stop stopColor="#fff9ea" />
          <stop offset="1" stopColor="#ffde9e" />
        </linearGradient>
        <linearGradient id="rock" x2=".3" y2="1">
          <stop stopColor="#73434c" />
          <stop offset="1" stopColor="#201d33" />
        </linearGradient>
        <linearGradient id="ridge" x2=".3" y2="1">
          <stop stopColor="#39304a" />
          <stop offset="1" stopColor="#111621" />
        </linearGradient>
        <pattern
          id="dust"
          width="271"
          height="129"
          patternUnits="userSpaceOnUse"
        >
          {Array.from({ length: 55 }, (_, i) => (
            <circle
              key={i}
              cx={(i * 137.57) % 271}
              cy={(i * i * 7.23) % 129}
              r={0.3 + (i % 5) * 0.14}
              fill="#fff1d7"
              opacity={0.16 + (i % 4) * 0.1}
            />
          ))}
        </pattern>
      </defs>
      <path fill="url(#twilight)" d="M0 0H900V252H0z" />
      <rect width="900" height="252" fill="url(#sky)" opacity=".9" />
      <path fill="url(#dust)" d="M0 0H900V149H0z" />
      <circle cx="657" cy="154" r="174" fill="url(#sunlight)" />
      <circle cx="657" cy="154" r="43" fill="#fff5c6" />
      <g className="haze" fill="#ffe0a1">
        <path
          opacity=".38"
          d="M367 111l89-5 48 1 40-3 52 6-44 2-39-2zm335 12l51-6 40 2 31-4 73 1-54 6z"
        />
        <path
          opacity=".62"
          d="M448 140l70-4 42 1 30-2 70 4-90 2zm177 20 117-5 46 4-110 2z"
        />
      </g>
      <path
        fill="#c46c52"
        d="M0 180h316l80-30 20 6 54-26 21 12 37-2 57 23 25-5 19 11 12-3 22 7 23-9 17 3 23-16 39-5 23-14 64 16 48-8v112H0z"
      />
      <path
        fill="#99505a"
        d="M168 240l205-68 39-6 42-21 60 28 36-15 83 29 24-4 17 2 44-21 23 3 66-34 34 10 59-17v126H168z"
      />
      <path
        fill="url(#rock)"
        d="M0 210l356-97 42 25 31-5 31 16 16 2 33 21 26-3 44 16 19 1 53 23 77-20 53-26 26-19 17-1 20-15 8 3 48-34v155H0z"
      />
      <path
        fill="#ee9761"
        opacity=".64"
        d="M356 113l42 25 31-5 31 16 16 2 33 21-42-16-6 2-31-18-5 5-34-4 12 7zm425 50 26-19 17-1 20-15-17 22-5-2-14 10 2-8z"
      />
      <path
        fill="#844354"
        d="M900 117l-54 46-18-2-21 18-21 3-51 21 57-34 14-11-7 11 28-17 24-5z"
      />
      <path
        fill="#e98a57"
        opacity=".72"
        d="M540 219l93-13 31-4 35-4 42 2-66 9 19 3-57 2 44 4-45 8-62-2 59-7z"
      />
      <path
        fill="url(#ridge)"
        d="M0 200l260-90 109 62 32-8 56 17 35-10 72 25 25 5 40 16 80 8 37-17 25-3 7-10 21-2 49-31 52-17v107H0z"
      />
      <path
        fill="#141825"
        d="M0 195l230-42 120 32 59 2 54 18 32-3 39 18 84 21 92 2 58-20 54-13 78-34v76H0z"
      />
      <g fill="#101420">
        {Array.from({ length: 90 }, (_, i) => {
          const x = 716 + i * 2.1,
            h = 4 + Math.pow(i / 89, 3) * 24 + ((i * 37) % 11);
          return (
            <path
              key={i}
              transform={
                "translate(" +
                x +
                " " +
                (254 - (x - 716) * 0.345 + 4 * Math.sin(i * 0.17)) +
                ") scale(" +
                h +
                ")"
              }
              d="M0-1l-.12.47h.056L-.19-.22h.08L-.23.12h.46L.11-.22h.08L.064-.53H.12z"
            />
          );
        })}
      </g>
      <path fill="#101420" d="M705 252l195-65v65z" />
      <path fill="url(#fade)" d="M0 0h900v252H0z" />
      <path
        className="trail"
        d="M378 194C456 195 542 123 525 89S457 124 519 140Q561 152 656 91"
        stroke="#ffe5b9"
        strokeWidth="1.9"
        strokeDasharray="6 9"
        strokeLinecap="round"
        fill="none"
      />
      <g className="fly">
        <path d="M591 64L812 25 676 97Z" fill="url(#snow)" />
        <path d="M676 97L812 25 679 86 655 148Z" fill="#ce6634" />
        <path d="M655 148L679 86 812 25Z" fill="#a3482a" />
        <path d="M655 148L687 94 721 106Z" fill="#ed914d" />
        <path d="M684 89L812 25 746 136Z" fill="url(#shadow)" />
        <path d="M684 89L812 25 746 136 701 97Z" fill="#fff5dd" />
        <path
          d="M591 64L812 25 685 90"
          fill="none"
          stroke="#fffcef"
          strokeWidth="2"
        />
      </g>
      {[
        [556, 51],
        [852, 78],
        [408, 112],
        [716, 24],
        [463, 56],
        [839, 37],
      ].map(([x, y], i) => (
        <path
          className="glint"
          key={x}
          style={{ animationDelay: -i * 1.3 + "s" }}
          transform={"translate(" + x + " " + y + ")"}
          fill="#ffedc8"
          d="M0 -5L1 -1 5 0 1 1 0 5 -1 1 -5 0 -1 -1Z"
        />
      ))}
    </svg>
  );
}

function Count({ value }) {
  const el = useRef(null),
    previous = useRef(0);
  useEffect(() => {
    const node = el.current,
      start = previous.current;
    previous.current = value;
    if (start === value || document.documentElement.dataset.motion === "off")
      return;
    let frame;
    const begin = performance.now();
    function draw(now) {
      const t =
        document.documentElement.dataset.motion === "off"
          ? 1
          : Math.max(0, Math.min(1, (now - begin) / 600));
      node.textContent = Math.round(
        start + (value - start) * (1 - (1 - t) ** 3),
      ).toLocaleString();
      if (t < 1) frame = requestAnimationFrame(draw);
    }
    frame = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(frame);
  }, [value]);
  return <strong ref={el}>{value.toLocaleString()}</strong>;
}

export function Overview({ d, go, name }) {
  const c = d.counts,
    now = new Date(),
    h = now.getHours();
  const todo = c.pending_approvals,
    unread = c.unread_threads;
  const action = todo
    ? ["Review drafts", "Approval queue"]
    : !d.accounts.length
      ? ["Connect account", "Accounts"]
      : unread
        ? ["Open inbox", "Inbox"]
        : c.leads
          ? ["New campaign", "Campaigns"]
          : ["Find leads", "Leads"];
  const info =
    todo || unread
      ? [
          todo &&
            (todo === 1
              ? "1 draft needs review"
              : todo + " drafts need review"),
          unread &&
            (unread === 1
              ? "1 unread conversation"
              : unread + " unread conversations"),
        ]
          .filter(Boolean)
          .join("  ·  ")
      : !d.accounts.length
        ? "Connect your mailbox to start tracking replies."
        : "You're all caught up on replies and approvals.";
  return (
    <>
      <div className="horizon">
        <Flight />
        <div className="brief">
          <div className="daystamp">
            <CalendarDays />
            {now.toLocaleDateString(undefined, {
              weekday: "long",
              month: "long",
              day: "numeric",
            })}
          </div>
          <h2>
            Good {h < 12 ? "morning" : h < 18 ? "afternoon" : "evening"}
            {name ? ", " + name : ""}
            <span>.</span>
          </h2>
          <p>{info}</p>
          <button className="primary" onClick={() => go(action[1])}>
            {action[0]}
            <ArrowRight />
          </button>
        </div>
      </div>
      <div className="metrics">
        {[
          ["Sent today", c.sent_today, "Analytics", Send, "gold"],
          ["Replies today", c.replies_today, "Inbox", Reply, "mint"],
          ["Awaiting review", todo, "Approval queue", ClipboardCheck, "purple"],
          ["Total leads", c.leads, "Leads", Users, "blue"],
        ].map(([label, n, page, Icon, tone], i) => (
          <button
            key={label}
            className={"metric " + tone}
            style={{ "--order": i }}
            onClick={() => go(page)}
          >
            <i className="badge">
              <Icon />
            </i>
            <span>{label}</span>
            <Count value={n} />
            <ArrowUpRight className="corner" />
          </button>
        ))}
      </div>
    </>
  );
}

export function ActivityChart({ d }) {
  const [days, range] = useState(7),
    [index, hover] = useState(null);
  const today = new Date(d.at).setUTCHours(0, 0, 0, 0);
  const points = Array.from({ length: days }, (_, i) => {
    const date = new Date(today - (days - i - 1) * 86400000),
      iso = date.toISOString().slice(0, 10);
    const row = d.trend.find((t) => t.day === iso);
    return {
      date: date.toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        timeZone: "UTC",
      }),
      sent: row?.sent || 0,
      replies: row?.replies || 0,
    };
  });
  const max = Math.max(0, ...points.flatMap((p) => [p.sent, p.replies]));
  const step = Math.max(1, Math.ceil(max / 4));
  const x = (i) => (100 * i) / (days - 1),
    y = (n) => 100 - (25 * n) / step;
  const active = points[index];
  return (
    <section className="activity-card">
      <div className="row">
        <h3>Outreach activity</h3>
        <div className="segments">
          {[7, 14].map((n) => (
            <button
              key={n}
              aria-pressed={n === days}
              onClick={() => {
                range(n);
                hover(null);
              }}
            >
              {n} days
            </button>
          ))}
        </div>
      </div>
      <div className="chart-key">
        <span>Sent</span>
        <span>Replies</span>
      </div>
      <div className="plot" key={days} onMouseLeave={() => hover(null)}>
        {[0, 1, 2, 3, 4].map((i) => (
          <div key={i} className="gridline" style={{ top: 25 * i + "%" }}>
            <span>{(4 - i) * step}</span>
          </div>
        ))}
        <svg
          viewBox="0 0 100 100"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          {["sent", "replies"].map((k) => {
            const line = points
              .map((p, i) => (i ? "L" : "M") + x(i) + " " + y(p[k]))
              .join(" ");
            return (
              <g key={k} className={k}>
                <defs>
                  <linearGradient id={"shading-" + k} x2="0" y2="1">
                    <stop stopColor="currentColor" stopOpacity=".24" />
                    <stop offset="1" stopColor="currentColor" stopOpacity="0" />
                  </linearGradient>
                </defs>
                <path
                  d={line + " L100 100H0Z"}
                  fill={"url(#shading-" + k + ")"}
                />
                <path
                  d={line}
                  className="curve"
                  vectorEffect="non-scaling-stroke"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.5"
                />
              </g>
            );
          })}
        </svg>
        {points.map((p, i) => (
          <button
            className="plot-point"
            key={i}
            aria-label={
              p.date + ", " + p.sent + " sent, " + p.replies + " replies"
            }
            style={{ left: x(i) + "%", width: 100 / (days - 1) + "%" }}
            onMouseEnter={() => hover(i)}
            onFocus={() => hover(i)}
            onBlur={() => hover(null)}
          >
            {["sent", "replies"].map((k) => (
              <i className={k} key={k} style={{ top: y(p[k]) + "%" }} />
            ))}
            {(days === 7 || i % 2 === 1) && <span>{p.date}</span>}
          </button>
        ))}
        {active && (
          <div
            className="readout"
            style={{ left: Math.min(80, Math.max(20, x(index))) + "%" }}
          >
            <b>{active.date}</b>
            <div>
              {active.sent} sent · {active.replies} replies
            </div>
          </div>
        )}
        {!max && !active && (
          <div className="empty-plot">
            <MailPlus />
            No activity in the last {days} days
          </div>
        )}
      </div>
    </section>
  );
}

export function Checklist({ d, go }) {
  const tasks = [
    ["Accounts", d.accounts.length, "Connect an account"],
    ["Models & voice", d.models.slots.assistant.running, "Load a local model"],
    ["Persona", d.onboarding_complete, "Set up your persona"],
    ["Leads", d.counts.leads, "Find leads"],
  ];
  const done = tasks.filter((t) => t[1]).length;
  return (
    <section className="checklist">
      <div className="row">
        <h3>Workspace setup</h3>
        <span className="progress-count">{done} of 4</span>
      </div>
      <div className="steps">
        {tasks.map(([p], i) => (
          <i key={p} className={i < done ? "done" : ""} />
        ))}
      </div>
      {tasks.map(([page, ok, label]) => (
        <button
          className={"setup" + (ok ? " complete" : "")}
          key={page}
          onClick={() => go(page)}
        >
          <span className="task-check">{!!ok && <Check />}</span>
          {label}
          <ChevronRight />
        </button>
      ))}
    </section>
  );
}

export function Jump({ pages, d, go, close }) {
  const dialog = useRef(null),
    [query, search] = useState(""),
    [pos, select] = useState(0);
  const choices = [
    ...Object.entries(pages).map(([p, Icon]) => ({ p, Icon, label: p })),
    ...d.recent_threads.map((t) => ({
      p: "Inbox",
      id: t.id,
      Icon: Inbox,
      label: t.subject || "(No subject)",
      tag: t.company,
    })),
  ].filter((o) =>
    (o.label + " " + (o.tag || ""))
      .toLowerCase()
      .includes(query.trim().toLowerCase()),
  );
  useEffect(() => {
    const el = dialog.current;
    el.showModal();
    el.querySelector("input").focus();
    return () => el.close();
  }, []);
  useEffect(
    () =>
      dialog.current
        .querySelector(".chosen")
        ?.scrollIntoView({ block: "nearest" }),
    [pos, query],
  );
  function visit(item) {
    if (item) {
      close();
      go(item.p, item.id);
    }
  }
  return (
    <dialog
      ref={dialog}
      className="jump"
      aria-label="Quick navigation"
      onCancel={close}
      onClick={(e) => {
        if (e.target === dialog.current) close();
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter" && e.target.tagName === "INPUT") {
          e.preventDefault();
          visit(choices[pos]);
        }
        if (["ArrowUp", "ArrowDown"].includes(e.key) && choices.length) {
          e.preventDefault();
          select(
            (pos + (e.key === "ArrowUp" ? -1 : 1) + choices.length) %
              choices.length,
          );
        }
      }}
    >
      <div>
        <div className="jump-bar">
          <Search />
          <input
            value={query}
            aria-label="Find pages or recent mail"
            placeholder="Find a page or recent conversation"
            onChange={(e) => {
              search(e.target.value);
              select(0);
            }}
          />
          <button onClick={close} aria-label="Close">
            <X />
          </button>
        </div>
        <div className="choices">
          {choices.map(({ label, Icon, tag, id }, i) => (
            <button
              key={id || label}
              className={i === pos ? "chosen" : ""}
              onFocus={() => select(i)}
              onClick={() => visit(choices[i])}
            >
              <Icon />
              <span>{label}</span>
              <small>{tag}</small>
              {i === pos && <CornerDownLeft />}
            </button>
          ))}
          {!choices.length && <p>No matching pages or recent mail.</p>}
        </div>
        <div className="jump-foot">↑ ↓ Navigate　 Enter Open　 Esc Close</div>
      </div>
    </dialog>
  );
}
