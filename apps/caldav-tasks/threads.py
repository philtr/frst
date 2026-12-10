from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from icalendar import Todo


@dataclass(eq=False)
class Post:
    href: str
    token: str
    task: Todo
    uid: str
    posted: datetime | None
    parent: "Post | None" = None
    replies: list["Post"] = field(default_factory=list)
    activity: datetime | None = None
    reply_count: int = 0


def timestamp(task):
    for key in ("CREATED", "DTSTAMP"):
        value = getattr(task.get(key), "dt", None)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value
    return None


def thread_posts(tasks, token_for):
    posts = [Post(href, token_for(href), task, str(task.get("UID", "")), timestamp(task))
             for href, task in tasks]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    posts.sort(key=lambda post: (post.posted or oldest, post.href))
    by_uid = defaultdict(list)
    for post in posts:
        if post.uid:
            by_uid[post.uid].append(post)
    unique = {uid: matches[0] for uid, matches in by_uid.items() if len(matches) == 1}

    parents = {}
    declared_parents = set()
    inverse = defaultdict(set)
    for post in posts:
        relations = post.task.get("RELATED-TO", [])
        if not isinstance(relations, list):
            relations = [relations]
        for relation in relations:
            kind = str(relation.params.get("RELTYPE", "PARENT")).upper()
            related = unique.get(str(relation))
            if kind == "PARENT":
                declared_parents.add(post)
                if related is not None and related is not post:
                    parents.setdefault(post, related)
            elif kind == "CHILD" and related is not None and related is not post:
                inverse[related].add(post)
    for post, candidates in inverse.items():
        if post not in declared_parents and len(candidates) == 1:
            parents[post] = next(iter(candidates))

    # Cut one edge per cycle so imported relationship data cannot hide any posts.
    visited = set()
    for post in posts:
        chain = set()
        current = post
        while current in parents and current not in visited and current not in chain:
            chain.add(current)
            current = parents[current]
        if current in chain:
            del parents[current]
        visited.update(chain)

    for post in posts:
        post.parent = parents.get(post)
        if post.parent is not None:
            post.parent.replies.append(post)

    roots = [post for post in posts if post.parent is None]
    for root in roots:
        for event, post in walk_posts(root):
            if event != "end":
                continue
            post.reply_count = sum(1 + reply.reply_count for reply in post.replies)
            post.activity = max(
                (date for date in [post.posted, *(reply.activity for reply in post.replies)] if date is not None),
                default=None,
            )
    roots.sort(key=lambda post: post.activity or oldest, reverse=True)
    return roots, {post.href: post for post in posts}


def walk_posts(root):
    """Yield markup boundaries without recursion, even for deeply nested replies."""
    stack = [("post", root)]
    while stack:
        event, post = stack.pop()
        yield event, post
        if event == "post":
            stack.append(("end", post))
            if post.replies:
                stack.append(("replies_end", post))
                stack.extend(("post", reply) for reply in reversed(post.replies))
                stack.append(("replies_start", post))
