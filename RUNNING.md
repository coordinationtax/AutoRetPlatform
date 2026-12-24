# Run Harrowquay, step by step

Everything here runs on a laptop. You need no cluster, no cloud account, no database server and no AI model:
the lab uses SQLite, plain files, and a stand-in model that always gives the same answers.

Allow about ten minutes. After the install step, nothing needs the internet.

## 1. Check what you have

| Tool | Version | Needed for |
|---|---|---|
| Python | 3.11 or later | Everything |
| make | any | Every command below |
| git | any | Getting the code |
| Go | 1.24 or later | Optional: the three Go services' own tests. Without Go they are skipped, not failed |

```shell
python3 --version
make --version
git --version
```

If something is missing:

- **Mac:** run `xcode-select --install` for make and git. Install Python from [python.org](https://www.python.org/downloads/), or with `brew install python`.
- **Ubuntu or Debian:** run `sudo apt install python3 python3-venv make git`.
- **Windows:** use WSL. In PowerShell run `wsl --install`, restart, open Ubuntu, then follow the Ubuntu line. The Makefile needs a Linux-style shell.

## 2. Get the code

```shell
git clone https://github.com/coordinationtax/AutoRetPlatform.git
cd AutoRetPlatform
```

Run every command below from this folder.

If you downloaded a zip instead, unzip it, open a terminal in the folder, and record a starting point:

```shell
git init && git add -A && git commit -m "Start"
```

## 3. Install

```shell
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Run `source .venv/bin/activate` again each time you open a new terminal.

## 4. Check that it works

```shell
make check
```

It takes one to two minutes. The last line should be close to this:

```
537 passed, 3 skipped in 61.77s
```

Two things are expected:

- One `WARN` line about `planner-b`. Chapter 22 explains it.
- Three skipped tests. They run only if you install OPA, Temporal or LangGraph.

A line starting with `FAIL` is not expected. See "If something goes wrong" below.

## 5. Take the tour

Each command stands alone, so you can run them in any order.

| Run | What you see | Chapter |
|---|---|---|
| `make clock` | Where one bad Monday lost 2 days, 11 hours and 43 minutes | 1 |
| `make replay` | A $380,000 order refused, with every reason, and a split order caught at the third try | 3 |
| `make gate` | An agent prepares a stock transfer; it commits only after two people approve | 11 |
| `make orchestrate` | One event opens a case, and the workflow takes it to a verified finish | 13 |
| `make leaver` | An approver leaves the company, and his approval stops counting | 19 |
| `make record` | A hidden instruction and personal data caught, then the full record of the decision | 20 |
| `make scorecard` | What each decision cost, and whether it worked | 22 |
| `make monday-replay` | Monday as it was, compared with Monday on the platform | 23 |

If you run only one, run `make monday-replay`. It ends the book's story:

```
interval            target     as it was    chapter 22         today
...
to commit                     2d 11h 43m           57m           57m
```

`make evals` ends with `Error 1` on purpose. It shows a newer model being blocked because it fails a test case.

## 6. Talk to the simulated retailer

Start the order, warehouse, purchasing and transport systems:

```shell
make estate
```

Leave it running. In a second terminal:

```shell
curl -s localhost:8080/healthz
curl -s localhost:8080/oms/available-to-promise/HOME-114
curl -s localhost:8080/wms/inventory/HOME-114
```

Press Ctrl+C in the first terminal to stop it.

## 7. Undo your changes

The book's "Break it" sections ask you to edit files. To put them back:

```shell
git checkout .
```

To clear everything the lab has written:

```shell
rm -rf build/ estate.db monday.db monday-events.jsonl
```

## Optional: use the real tools

Install any of these to swap a lab stand-in for the open-source project the book names:

```shell
python -m pip install -e ".[mcp]"        # Chapter 12: tool server over the Model Context Protocol
python -m pip install -e ".[temporal]"   # Chapter 13: workflows on Temporal
python -m pip install -e ".[agents]"     # Chapter 16: the agent graph on LangGraph
```

`make policy-conformance` compares the policy with Open Policy Agent. It needs the `opa` program.

## Optional: run it on a local cluster

You need Docker, kind and kubectl. The second command also needs istioctl.

```shell
make lab-up      # create a three-node cluster and deploy the simulated retailer
make bootstrap   # install Istio and Argo CD
make lab-down    # delete the cluster
```

Before `make bootstrap`, replace `https://github.com/your-org/harrowquay.git` with your fork's address in
`platform/gitops/root.yaml` and in every file in `platform/gitops/apps/` that has it. Then commit and push.
Chapters 4 and 5 explain each step. The automated tests check these files, but they do not start a cluster.

## If something goes wrong

| You see | Do this |
|---|---|
| `python3: command not found`, or an old version | Install Python 3.11 or later. If yours is called `python`, run `make PYTHON=python check` |
| `No module named 'yaml'`, `'jsonschema'` or `'pytest'` | Run `source .venv/bin/activate`, then the install command in step 3 |
| `No module named 'harrowquay_tools'` | Go to the repository's main folder and repeat step 3 |
| `Address already in use` from `make estate` | Another program is using port 8080. Stop it and try again |
| `FAIL ... is out of date: run make <name>` | You edited a source file. Run the command it names, then `make check` |
| `skip  Go is not installed` | Nothing is wrong. Install Go only if you want those tests |

Appendix B of the book walks through every chapter's commands with the output to expect.
