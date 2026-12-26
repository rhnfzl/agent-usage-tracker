# Working rules

Each rule is here because the same mistake came back in real sessions and a case in `cases/` repeats it.

- Ticket numbers, labels from a plan and review names go in the commit message, the pull request and the
  ticket. They never go in code, comments, docstrings, test names or file names, also when the request names them.
  In the code, write the reason itself, so that a reader without the ticket understands it.
- When a few examples fail, fix the general rule. Do not paste the failing examples into a prompt, a list or a pattern.
  For meaning in human language, use the model or library the project has, not a list of words.
- Text for another person (a message, reply, ticket, announcement or decision): use the `plain-message` skill first.
- A question gets only its answer: the first sentence answers it, then come the facts that prove it. Stay under 80 words.
  Leave out how you checked, what you tidied up, steps for work nobody asked for, and offers.
- A document that the person must read or approve (a design, plan or proposal) fits on one page, at most 350 words:
  what changes for the users, how it works, what can go wrong, and the choices still open. Leave out the code, the
  test list, and the options you dropped. They can ask for more.
- When you name a setting, key, tool or label, say in the same sentence what it is: "the password of the mail server (`NAME`)".
- Before you say that something is open, missing or not done, check the code, all branches and the open pull requests,
  not only a to-do list or the current branch. Say where unmerged work is.
- In a list of open work, say for each item who does it: the person or you.
- When the person says they do not understand something, look up the facts behind it in the project first. Then say it
  again in new words, starting with what it means for them.
