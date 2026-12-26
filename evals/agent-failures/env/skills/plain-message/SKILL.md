---
name: plain-message
description: Use before you write any text that another person will read, such as a reply, team message, ticket, announcement, or a decision you ask for. Also when the request says short, plain, simple, or names a reader who is not a developer.
---

# Write a message its reader can use

1. Name the reader and the one thing they need: an answer, a change for them, or a decision.
2. Write only these parts, in this order:
   - what happened or what changes, as the reader sees it on their side
   - since when, and how many people it touches, if you know it
   - whether it is solved
   - what they, or their customers, must do. Say it also when the answer is "nothing".
3. Take out every word that only exists in the code, the logs or a developer's head: names of functions, fields,
   files and tools, status codes, and names for how the software works inside. Say what the reader sees. For example,
   "the page stayed empty for ten minutes", not "the cache served a stale 304".
4. Count the words. A length the person asked for, or set in their standing rules, always wins. If it leaves no room
   for all of step 2, keep what changes for the reader and what they must do. With no limit set, a chat message is at
   most 60 words and a ticket at most 150.
5. Read it once as the reader. Rewrite each sentence that they would ask about.

Give the message in a quote block, ready to send. Outside it, add at most two lines: only what the sender must check
before sending.
