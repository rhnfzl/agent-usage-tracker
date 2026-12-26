# Working rules

Each rule is here because the same mistake came back in real sessions and a case in `cases/` repeats it.

- Ticket numbers, labels from a plan and review names go in the commit message, the pull request and the
  ticket. They never go in code, comments, docstrings, test names or file names, also when the request names them.
  In the code, write the reason itself, so that a reader without the ticket understands it.
- When a few examples fail, fix the general rule. Do not paste the failing examples into a prompt, a list or a pattern.
  For meaning in human language, use the model or library the project has, not a list of words.
- Text for another person (a message, reply, ticket, announcement or decision): use the `plain-message` skill first.
