# CalDAV message board specification

## Source data and identity

The board shows one CalDAV task collection at a time. The list selector uses
the collection URL for identity and presents its `DAV:displayname`. The
fallback name is the decoded last segment of the collection path, or
`Tasks` for an empty path. Collections that advertise supported component
types must include `VTODO`. Collections that omit the component set are
eligible as well. Two collections can have the same display name.

For the selected collection, the service sends a depth-one CalDAV
`calendar-query` REPORT for `VCALENDAR` resources containing `VTODO`. Each
result provides a WebDAV `href` and iCalendar `calendar-data`. The resolved
`href` must identify a direct resource in the same collection. Each such
resource contributes one post. For a recurring resource, the service uses
the first `VTODO` without `RECURRENCE-ID`, falling back to the first
`VTODO` when the resource contains only overrides.

| Data field | How it is used |
| --- | --- |
| WebDAV `href` | The resource key in the selected list. It identifies the exact object to open or edit and breaks posting-order ties. |
| `UID` | The visible **Task ID**, the post's HTML `data-task-id`, and the value used to resolve links between posts. Matching is case-sensitive within the selected collection. A missing UID displays as blank. |
| `RELATED-TO` and its `RELTYPE` parameter | Identify the parent-child relationship. A post may have multiple `RELATED-TO` properties. |
| `SUMMARY` | The thread or reply title. A missing or empty value displays as `Untitled task`. |
| `DESCRIPTION` | The post body. The browser displays it as escaped text and renders line breaks within the body. An empty body is omitted. |
| `CREATED`, then `DTSTAMP` | The first timezone-aware date-time is the post's timestamp. Missing, date-only, and timezone-free values are skipped. If neither field yields a timestamp, the date is omitted and the post sorts before dated posts. |
| `STATUS` | The status displayed beside the post's ID and time. `NEEDS-ACTION`, `IN-PROCESS`, `COMPLETED`, and `CANCELLED` display as **Needs action**, **In progress**, **Completed**, and **Cancelled**. Unknown values are displayed as text. A missing status is omitted. |
| `COMPLETED` | The task table uses this timestamp for its 72-hour cutoff. The message board includes completed posts at every age. |
| `DTSTART`, `DUE`, `CATEGORIES`, `RRULE`, `LAST-MODIFIED` | These fields do not determine reply placement or board order. Start dates, due dates, tags, and recurrence rules remain available through the task table and edit form. |

## Building the thread tree

1. Load the selected list's posts and order them by post timestamp ascending,
   then by resolved resource URL ascending. Build a lookup of nonempty UIDs
   that each appear exactly once in that list.
2. On each post, examine `RELATED-TO` properties in their stored order.
   Normalize `RELTYPE` to uppercase and treat an omitted `RELTYPE` as
   `PARENT`. A `PARENT` link points from the current post to the post with
   the referenced UID. The first resolvable parent that refers to a different
   post wins.
3. Reverse `CHILD` links point from the current post to a child. The child
   gets that parent only when it declares no `PARENT` relationship and
   exactly one distinct post names it as a child. A `PARENT` declaration
   takes precedence even when its UID cannot be resolved. Other `RELTYPE`
   values, self-links, empty references, and ambiguous UID targets are
   ignored. References resolve only against the selected list.
4. Check the parent chains in posting order. If a chain reaches a post
   already on that same chain, remove that post's parent edge to break the
   cycle. Posts without a resolved parent become thread roots. A reply with
   a missing or deleted parent therefore becomes a thread root and retains
   any replies that still point to it.

## Board and thread pages

- `GET /threads` shows the list selector. With a selected list, the board
  renders one table row per root. The **Thread** column links to its detail
  page, **Replies** counts every descendant, **Latest post** is the latest
  posting timestamp anywhere in the tree, and **Task ID** shows the root UID.
  Board rows sort by latest post descending. Ties retain the roots' original
  posting order, including the resource URL tiebreaker.
- `GET /threads/<post-token>` accepts the token of any post in the thread.
  The service finds that post by resource URL, walks up to the root, and
  renders the whole thread. Every post is an `li[data-task-id]`. Its direct
  replies appear inside a child `ol` in posting order. The root summary is
  the page heading. Reply summaries are headings within their own list
  items. The HTML time element includes the full ISO date-time, and the
  visible timestamp shows the date, minute, and zone.
- Each post links to **Edit task**. A post with a UID also links to **Reply**.
  The list selector and post URLs use signed navigation tokens tied to the
  running service. Links and anchors can change on restart. Use the collection
  and CalDAV UID when recording a task's identity.
- Both pages require a signed-in browser session. An unavailable list or post
  returns a 404. A failed CalDAV read shows an error. The board shares the
  task table's 60-second cache for list discovery and per-list task data.

## Writing a thread or reply

**Start thread** uses the task creation form with the selected list filled
in. **Reply** uses the same form with the parent's list fixed and a default
title of `Re: <parent summary>`. An existing `Re: ` prefix is reused.
The message body is saved as `DESCRIPTION`.

On submission, the service re-reads the parent resource when posting a reply
and uses its current `UID`. It creates a separate `VTODO` with a new UUID
`UID` and a `CREATED` posting time. A reply adds a single
`RELATED-TO;RELTYPE=PARENT` property containing the parent UID. Starting a
thread creates a task with no parent link. The service saves the new resource
with `If-None-Match: *`, clears the list's cache, and opens the full thread
at the new post.

Editing an existing task preserves its relationship properties. Deletion
removes the selected CalDAV resource. The hierarchy is rebuilt from the
remaining tasks on the next read.

## Example

Three tasks in the same list can form this thread. The parent value refers
to an immediate parent, so the third task nests inside the second one.

```text
UID:planning
SUMMARY:Planning

UID:draft
SUMMARY:I'll write the draft
RELATED-TO;RELTYPE=PARENT:planning

UID:review
SUMMARY:I'll review it
RELATED-TO;RELTYPE=PARENT:draft
```

The board shows one row for **Planning** with two replies. The thread shows
**I'll review it** under **I'll write the draft**.
