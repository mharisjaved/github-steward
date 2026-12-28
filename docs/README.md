# Documentation

Read in this order. The first two take about ten minutes.

1. [Product](product.md): the goal, the problem, who it is for, and what is in and out.
2. [Architecture](architecture.md): the parts, how a check runs, and the data. To
   click through it, open `docs/architecture.html` in a browser.
3. [Decisions](decisions/README.md): why it is built this way, and what was given up.
4. [Specs](specs/README.md): what each feature must do, written before its code
   (0001 was written together with it).
5. [Security](security.md): what is protected, from whom, and what is still open.
6. [Process](process.md): how a change goes from an idea to `main`, and who decides what.
7. [Cards](cards/README.md): each piece of work, explained before it is built.
8. [Implementation log](implementation-log.md): what was really built, and what is still open.
9. [Findings](findings/README.md): faults that AI agents found in this project, how they
   were proven, and what is still open.

Each fact lives in one place. If a document and the code disagree, the code is what
runs and the document has a bug: fix it in the same change.
