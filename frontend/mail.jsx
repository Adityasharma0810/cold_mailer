import React, { useMemo, useState } from "react";
import { ChevronDown, ChevronUp, Paperclip, ExternalLink } from "lucide-react";

export function displayDate(input, short = false) {
  if (!input) return "";
  const date = new Date(input);
  if (Number.isNaN(date.getTime())) return input;
  const now = new Date();
  if (short && date.toDateString() === now.toDateString())
    return date.toLocaleTimeString(undefined, {
      hour: "numeric",
      minute: "2-digit",
    });
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    year:
      short && date.getFullYear() === now.getFullYear() ? undefined : "numeric",
    ...(!short && { hour: "numeric", minute: "2-digit" }),
  });
}

// Read only the server's formatting vocabulary. No HTML strings, CSS or
// attributes from the sender are assigned to elements in the desktop app.
const tags = {
  block: "div",
  paragraph: "div",
  heading: "div",
  quote: "blockquote",
  list: "ul",
  ordered: "ol",
  item: "li",
  cell: "span",
  bold: "strong",
  italic: "i",
  pre: "pre",
  code: "code",
  strike: "s",
  underline: "u",
};
function Link({ url, label }) {
  let host;
  try {
    const dest = new URL(url);
    if (
      !["https:", "http:"].includes(dest.protocol) ||
      dest.username ||
      dest.password
    )
      return label;
    host = dest.hostname;
  } catch {
    return label;
  }
  return (
    <button
      type="button"
      className="mail-link"
      title={url}
      onClick={() => window.desktop?.control("mail-link", url)}
    >
      {/^https?:\/\/\S+$/i.test(label) && label.length > 60 ? host : label}
      <ExternalLink />
    </button>
  );
}
function plainLinks(text) {
  return text
    .split(/(https?:\/\/[^\s<>"']+)/gi)
    .map((s, i) => (i % 2 ? <Link key={i} label={s} url={s} /> : s));
}
function formatted(nodes) {
  return nodes.map((n, i) => {
    if (typeof n === "string")
      return /https?:\/\//i.test(n) ? (
        <React.Fragment key={i}>{plainLinks(n)}</React.Fragment>
      ) : (
        n
      );
    if (n.kind === "break") return <br key={i} />;
    if (n.kind === "rule") return <hr key={i} />;
    if (n.kind === "link") return <Link key={i} url={n.url} label={n.text} />;
    const Tag = tags[n.kind];
    return (
      Tag && (
        <Tag key={i} className={"mail-" + n.kind}>
          {formatted(n.children)}
        </Tag>
      )
    );
  });
}
export function MessageReader({ message: m, latest, children }) {
  const [expanded, expand] = useState(latest),
    [text, showText] = useState(false);
  const rich = !!m.reader?.length;
  const contents = useMemo(
    () =>
      expanded &&
      (rich && !text
        ? formatted(m.reader)
        : text
          ? m.body_text
          : plainLinks(m.body_text || m.snippet || "")),
    [expanded, rich, text, m],
  );
  const recipients = (Array.isArray(m.to_list) ? m.to_list : [])
    .map((r) => (typeof r === "string" ? r : r?.email))
    .filter(Boolean)
    .join(", ");
  return (
    <article className="letter">
      <button
        className="letter-head"
        aria-expanded={expanded}
        onClick={() => expand(!expanded)}
      >
        <span>
          <strong>{m.from_addr || "Unknown sender"}</strong>
          {expanded && recipients && <small>To {recipients}</small>}
          {!expanded && <small>{m.snippet || m.subject}</small>}
        </span>
        <time>{displayDate(m.date)}</time>
        {expanded ? <ChevronUp /> : <ChevronDown />}
      </button>
      {expanded && (
        <>
          <div className="row reader-options">
            <small>{rich ? "Remote images blocked" : "Text message"}</small>
            <div className="segments">
              {["Reader", "Plain text"].map((mode, i) => (
                <button
                  key={mode}
                  aria-pressed={text === !!i}
                  onClick={() => showText(!!i)}
                >
                  {mode}
                </button>
              ))}
            </div>
          </div>
          <div
            className={"mail-body" + (rich && !text ? " rich" : " plain")}
            dir="auto"
          >
            {rich || m.body_text || m.snippet
              ? contents
              : "This message has no readable text. It may contain only images or attachments."}
          </div>
          {!!m.attachment_names?.length && (
            <div className="attached-files">
              <b>Attachments</b>
              {m.attachment_names.map((name, i) => (
                <span key={i}>
                  <Paperclip />
                  {name}
                </span>
              ))}
            </div>
          )}
          {children}
        </>
      )}
    </article>
  );
}
