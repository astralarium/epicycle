## Writing

These writing rules hold for the repo whose `AGENTS.md` places this block.

### Prose

State what is, and negate where the negative is the fact.
Cut words that add nothing.
Write the plain way.
Models: "List commands with `epc`; print usage with `epc <command> -h`." for an instruction,
"decisions with reasons, evidence, and alternatives" for a list.
Keep a clause, a parenthetical or the words after a colon only where the reader needs the fact.
Be clear and direct; avoid convoluted language.
Give each list item one condition and a plain verb.
Repeat the noun where "it" or "one" leaves the reader guessing.
Guides and skills say what to do and where to look;
how a mechanism works lives in its code.
Help, usage text, messages, docs and plans give the essentials for use.
An error message is one line: what failed and the fix.

Write committed prose in semantic lines: each sentence starts a line.
A sentence past 100 columns, its indentation included, breaks after a clause.
An edit rebreaks only its own sentence.
Front matter, between its opening `---` lines,
keeps each field on one line: the harness reads a field from its one line.
The rule covers Markdown outside fenced blocks and tables, and doc comments.

### Comments

Most functions take no doc comment: the name, the signature and the body say what one does.
A doc comment states what a caller reads in none of them:
a return or argument shape the code leaves implicit, a side effect, a refusal, a reason.
A fact the code states is dropped, never moved to another comment.
A file's top doc is its one-line essence;
a script run as a command adds its usage and environment,
or names the command that prints one the code generates.

Comments follow the prose rules.
Be concrete, not aphoristic.
Comment the code it's attached to, not consumers elsewhere.
