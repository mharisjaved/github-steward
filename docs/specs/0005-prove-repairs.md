# 0005: Prove repairs

Status: Built, not released

## Why

"I only review and accept." A yes to a repair rests on a few facts that were collected by hand: its
test fails without it and passes with it, nothing else broke, and it can be refused without losing
the other repairs. One command collects them, for any Python project that has its tests in pytest.

## What the user sees

```bash
uv run python -m release_check repairs PROJECT START BRANCH --tests tests --page repairs.html
```

```text
3e1f0c2 fix: count the last page
   Is the fault shown?       yes: fails before it, passes with it: 1 test
   Do the other tests hold?  yes: the other tests still pass: 12 tests
   Can it be refused alone?  no: a later repair changes the same lines, so it needs a hand:
```

The same is on a local page, with a yes and a no to mark for each repair. The page turns the marks
into a short text to copy.

## Rules

One commit is one repair and brings its own test.

1. **Shown** means: at least one test in the files that the commit changes fails on the code before and
   passes on the commit, twice, each time in a fresh copy. For the run before, only the test files of the
   commit are laid over the older code. All tests run each time, because one test can depend on what another
   one loads. The same files are not tried a third time: without the last repair, the code is the code
   before it. "All tests" always means those named with `--tests`.
2. A commit that brings no test file gets `no test`. If its test passed before as well, fails after, was
   skipped, or could not start on the code before, the answer is never `yes`.
3. A test that passed on the commit before and fails now is named beside the commit that broke it. So is one
   that no longer runs. A commit that changes older tests, or adds or changes a `conftest.py`, gets a `yes`
   that names them, because a weaker test also passes. A test file is one in which pytest found a test,
   whatever its name. Code of the program with examples for `doctest` is not: its examples run, and no more.
   Where a file lost names of tests and got others, the page says how many, and how many of the new ones
   pass. It does not say that they are the same tests, and a `no` stays. A test that was skipped, as a whole
   or in part, and fails now counts as broken. With nothing to compare, the answer is `no test`.
4. A repair can be refused alone when Git takes it out of the end of the branch without a conflict, and
   every test passes that passed there, except those that began to pass with this repair.
5. Whatever goes wrong with the check itself gives `could not be shown`: a run that takes too long, no
   result from pytest, a run in which a collected test did not come to its end, whatever the exit status, or
   a test that ends differently the second time.
6. The project stays byte for byte as it is. The work happens in a temporary clone, and the copies hold only
   what is in Git: no ignored file.
7. The tests run with the project's own packages: those of `PROJECT/.venv/bin/python`, or of `--python`. The
   code of these packages is copied to a temporary folder, because some packages look for a file with keys,
   such as `.env`, in all folders above their own. The tests get the language, a `PATH` with that Python and
   the system, and empty temporary folders. They get no other setting, so no key or token, except those that
   the person names: `--setting NAME=VALUE`, or `--setting NAME` to take over the value of this name. They
   go to the tests only. The page and the output list the names, not the values, and a value of more than
   four characters is replaced by its name wherever a test shows it. Only what is plainly harmless is passed
   on: an address on this computer without a password, or a word of at most 16 letters and digits. No
   message repeats what was typed, because a person can forget the name. A name that reads like a secret is
   refused, and one that could change what the runs show, such as `PYTEST_ADDOPTS`. It is a refusal and not
   a warning, because a warning comes after the tests have the secret.
8. The code that is tested is the copy. An installed link to the project's folder, as `uv sync` makes, is
   turned to the copy. If a test loads code from the folder all the same, or a module among the installed
   packages that the copy has as well, the run does not count, unless that module came with a package of
   another name than the project. Only the process of pytest is watched, so pytest-xdist is switched off,
   and a run that gives its tests to other processes does not count.
9. A title stays one line, without control characters. Titles, test names and messages from the project are
   shown as text, never as HTML.

`--tests PATH` is required, is a path inside the project, and can be repeated: name the tests that touch
nothing real, because others could reach a real service. No other test runs, also when the settings of the
project name more. `--seconds N` is the limit for one run, 120 by default. Tests that need a database get a
throwaway one on this computer, a new one for each call:

```bash
--setting TEST_DATABASE_URL=postgresql://tester@127.0.0.1:5432/postgres
```

All runs share it, one after the other and never at the same time. Two runs at once could take each
other's port, file or database, and a test that fails because of that looks like a fault. So the time
is that of the named tests, twice for each of three results of a repair: name only those that matter.
The older code of a repair runs before the newer, and the third question comes last, so that what newer
code leaves behind does not look like a fault of the older.

`--lines FILE` adds three plain sentences for a repair:

```toml
["3e1f0c2"]
before = "The last page is missing."
after = "All pages are counted."
risk = "Reports made earlier keep the old number."
```

## Not included

Searching, repairing, merging, pushing, starting by itself, other languages than Python, an AI in the command,
and branches with merge commits.

## How we know it works

`tests/unit/test_release_repairs.py` plants bad repairs in a made-up project. Each must be caught: the test
passed before, another test broke, it cannot be taken out alone, the test hangs, the test never ran. The
other cases there were found by a review that tried to get a wrong `yes`.

## Known limits

- `yes` says that this fault is gone and the known tests hold. It does not say that the repair is good.
- It helps against careless repairs, not against somebody who wants to deceive.
- The tests are code of the project and run with the rights of the user, and the network is open to them.
  Use this only on code you would run yourself. Such code could also write its own result.
- Copies are fresh, but a database given with `--setting` is not. If a test leaves something there, a later
  run can find it and pass or fail because of it. The page says so. An address on this computer can also
  lead to another one, through a tunnel.
- All commits run with the same installed packages. A repair that needs a new package cannot be shown
  before that package is installed.
- Commands that the project installs, such as its own command line program, are not on the `PATH`, because
  they start the code in its folder. A test that calls one by name does not pass here.
- A repair can also be a changed setting or data file. The page does not tell that from changed code.
- A test that crashes on the code before counts as failing. A crash can also mean that the test uses
  something the repair adds. If no test failed at its own comparison, the answer says so without unfolding.
- A test that reads code of the project's folder by its full path, through `importlib`, is not noticed.
- Only the code of the installed packages is copied. A test that writes to another file of such a package
  changes the file in the project's environment.
- An installed link to a neighbour project is not followed, so its code is not found.
- A `.pth` file of an installed package does not run. So `import distutils`, which needs the one of
  setuptools, does not work on Python 3.12.
- When Python itself lies inside the project's folder, its own files count as code from there, and nothing
  can be shown.
- When a folder of the project has the name of an installed package that the tests load, and the project
  names itself only in a `setup.py`, nothing can be shown.
- A submodule is empty in the copies.
- Code in a subfolder such as `backend/` is not found from the top of the project.
- A test that fails first and passes when a plugin repeats it counts as failing, so nobody sees when a
  repair breaks it.
- A test with a skipped part counts as skipped, so it cannot show a fault.
- Examples for `doctest` in the code of the program cannot show a fault, and a change to them is not named.
